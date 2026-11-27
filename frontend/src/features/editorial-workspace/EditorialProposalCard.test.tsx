import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";

import { editorialWorkspaceQueryKeys } from "./editorialWorkspaceQueries";
import { EditorialProposalCard } from "./EditorialProposalCard";

afterEach(() => {
  vi.restoreAllMocks();
  vi.unstubAllGlobals();
});

describe("EditorialProposalCard", () => {
  it("loads the persisted proposal as read-only content", async () => {
    const proposal = {
      id: "proposal-1",
      subject_id: "subject-1",
      production_run_id: "run-1",
      occurrence_id: "occurrence-1",
      thread_id: "thread-1",
      origin: "manual_patch",
      state: "proposed",
      state_version: 1,
      operation: "rewrite_title",
      base_artifact_id: "artifact-1",
      base_artifact_version: 4,
      base_canonical_sha256: "a".repeat(64),
      base_text: "Titre actuel synthétique",
      patch_sha256: "b".repeat(64),
      patch: {
        schema_version: "editorial-patch-v1",
        operation: "rewrite_title",
        target: { kind: "title" },
        target_id: "target-1",
        occurrence_id: "occurrence-1",
        before_hash: "c".repeat(64),
        after: "Titre proposé synthétique",
        rationale: "Raison synthétique",
      },
      diagnostics: {},
      human_override: {
        actor_id: "actor-1",
        reason: "Validation humaine après vérification indépendante.",
        literals: [
          {
            kind: "ipv4",
            value: "203.0.113.8",
            start: 0,
            end: 11,
          },
        ],
        request_sha256: "d".repeat(64),
        base_synthesis_artifact_id: "artifact-base",
        base_synthesis_artifact_version: 3,
        base_synthesis_artifact_sha256: "e".repeat(64),
        target_occurrence_id: "occurrence-1",
        text_sha256: "f".repeat(64),
        created_at: "2026-11-19T12:00:00Z",
      },
      created_at: "2026-11-19T12:00:00Z",
    };
    const fetchMock = vi.fn<typeof fetch>(() =>
      Promise.resolve(
        new Response(JSON.stringify(proposal), {
          status: 200,
          headers: { "Content-Type": "application/json" },
        }),
      ),
    );
    vi.stubGlobal("fetch", fetchMock);
    const client = new QueryClient({
      defaultOptions: { queries: { retry: false } },
    });

    render(
      <QueryClientProvider client={client}>
        <EditorialProposalCard
          subjectId="subject-1"
          occurrenceId="occurrence-1"
          proposalId="proposal-1"
        />
      </QueryClientProvider>,
    );

    expect(await screen.findByText("Titre proposé synthétique")).toBeVisible();
    expect(screen.getByText("Modification manuelle")).toBeVisible();
    expect(screen.getByText("Dérogation humaine")).toBeVisible();
    expect(
      screen.getByText("Validation humaine après vérification indépendante."),
    ).toBeVisible();
    expect(screen.getByText("203.0.113.8")).toBeVisible();
    expect(screen.getByText("Proposition à consulter")).toBeVisible();
    expect(screen.getByText("Base canonique · version 4")).toBeVisible();
    expect(screen.getByRole("button", { name: "Accepter" })).toBeVisible();
    expect(screen.getByRole("button", { name: "Rejeter" })).toBeVisible();
    expect(fetchMock).toHaveBeenCalledWith(
      "/api/subjects/subject-1/editor/threads/occurrence-1/proposals/proposal-1",
      undefined,
    );
  });

  it("shows a structured table insertion with its anchor and consultable evidence", async () => {
    const anchorId = "22222222-2222-4222-8222-222222222222";
    const sourceDocumentId = "11111111-1111-4111-8111-111111111111";
    const evidenceKey = "d".repeat(64);
    const proposal = {
      id: "proposal-table",
      subject_id: "subject-1",
      production_run_id: "run-1",
      occurrence_id: anchorId,
      thread_id: null,
      origin: "manual_patch",
      state: "proposed",
      state_version: 1,
      operation: "create_table",
      base_artifact_id: "enrichment-1",
      base_artifact_version: 2,
      base_canonical_sha256: "a".repeat(64),
      base_text: null,
      patch_sha256: "b".repeat(64),
      patch: {
        schema_version: "editorial-patch-v1",
        operation: "create_table",
        target: {
          kind: "enrichment_element",
          placement: {
            kind: "after_paragraph",
            anchor_block_id: anchorId,
          },
        },
        target_id: "target-table-1",
        occurrence_id: anchorId,
        before_hash: "c".repeat(64),
        rationale: "Insertion manuelle fondée sur les preuves choisies.",
        enrichment_patch: {
          tables: [
            {
              key: "table-1",
              kind: "custom",
              title: "Résumé synthétique",
              caption: "Informations rapportées",
              columns: [
                { key: "item", label: "Élément" },
                { key: "value", label: "Valeur" },
              ],
              rows: [
                {
                  cells: ["Échantillon", "Confirmé"],
                  evidence_handles: ["fact-1"],
                },
              ],
              placement: {
                kind: "after_paragraph",
                anchor_block_id: anchorId,
              },
              purpose: {
                question: "Quelles informations sont rapportées ?",
                available_data: "Informations du passage.",
                comprehension_gain: "Lecture structurée.",
                scope: "Paragraphe d’ancrage.",
                evidence_handles: ["fact-1"],
                knowledge_limits: "Aucune extrapolation.",
                placement_reason: "Après le paragraphe.",
              },
            },
          ],
        },
        evidence_refs: [
          {
            source_document_id: sourceDocumentId,
            kind: "fact",
            evidence_key: evidenceKey,
          },
        ],
      },
      diagnostics: {},
      created_at: "2026-11-21T12:00:00Z",
    };
    vi.stubGlobal(
      "fetch",
      vi.fn<typeof fetch>(() =>
        Promise.resolve(
          new Response(JSON.stringify(proposal), {
            status: 200,
            headers: { "Content-Type": "application/json" },
          }),
        ),
      ),
    );
    const client = new QueryClient({
      defaultOptions: { queries: { retry: false } },
    });

    render(
      <QueryClientProvider client={client}>
        <EditorialProposalCard
          subjectId="subject-1"
          occurrenceId={anchorId}
          proposalId="proposal-table"
        />
      </QueryClientProvider>,
    );

    expect(await screen.findByText("Insertion de tableau")).toBeVisible();
    expect(
      screen.getByRole("table", { name: "Résumé synthétique" }),
    ).toBeVisible();
    expect(screen.getByText("Résumé synthétique")).toBeVisible();
    expect(
      screen.getByText("Quelles informations sont rapportées ?"),
    ).toBeVisible();
    expect(screen.getByText("Échantillon")).toBeVisible();
    expect(screen.getByText("Après ce paragraphe")).toBeVisible();
    expect(screen.getByText(`Ancre · ${anchorId}`)).not.toBeVisible();
    expect(
      screen.getByText(`Source ${sourceDocumentId} · fact`),
    ).not.toBeVisible();
    fireEvent.click(screen.getByText("Détails de la proposition"));
    expect(screen.getByText(`Ancre · ${anchorId}`)).toBeVisible();
    fireEvent.click(screen.getByText("Preuves associées"));
    expect(screen.getByText(evidenceKey)).toBeVisible();
    expect(screen.getByText(`Source ${sourceDocumentId} · fact`)).toBeVisible();
    expect(screen.getByRole("button", { name: "Accepter" })).toBeVisible();
    expect(screen.getByRole("button", { name: "Rejeter" })).toBeVisible();
  });

  it("shows a diagram insertion with its paragraph anchor and diagram diff", async () => {
    const anchorId = "22222222-2222-4222-8222-222222222222";
    const sourceDocumentId = "11111111-1111-4111-8111-111111111111";
    const evidenceKey = "d".repeat(64);
    const proposal = {
      id: "proposal-diagram",
      subject_id: "subject-1",
      production_run_id: "run-1",
      occurrence_id: anchorId,
      thread_id: null,
      origin: "bridge_draft",
      state: "proposed",
      state_version: 1,
      operation: "create_diagram",
      base_artifact_id: "enrichment-1",
      base_artifact_version: 2,
      base_canonical_sha256: "a".repeat(64),
      base_text: null,
      patch_sha256: "b".repeat(64),
      patch: {
        schema_version: "editorial-patch-v1",
        operation: "create_diagram",
        target: {
          kind: "enrichment_element",
          placement: {
            kind: "after_paragraph",
            anchor_block_id: anchorId,
          },
        },
        target_id: "target-diagram-1",
        occurrence_id: anchorId,
        before_hash: "c".repeat(64),
        rationale: "Insertion fondée sur les étapes décrites.",
        enrichment_patch: {
          diagrams: [
            {
              key: "loader_flow",
              title: "Flux documenté",
              caption: "Étapes rapportées par la source.",
              direction: "left_to_right",
              nodes: [
                { node_id: "loader", label: "Loader" },
                { node_id: "payload", label: "Payload" },
                { node_id: "execution", label: "Execution" },
              ],
              edges: [
                {
                  source_node_id: "loader",
                  target_node_id: "payload",
                  label: "downloads",
                },
                {
                  source_node_id: "payload",
                  target_node_id: "execution",
                  label: "starts",
                },
              ],
            },
          ],
        },
        evidence_refs: [
          {
            source_document_id: sourceDocumentId,
            kind: "fact",
            evidence_key: evidenceKey,
          },
        ],
      },
      diagnostics: {},
      created_at: "2026-11-21T12:00:00Z",
    };
    vi.stubGlobal(
      "fetch",
      vi.fn<typeof fetch>(() =>
        Promise.resolve(
          new Response(JSON.stringify(proposal), {
            status: 200,
            headers: { "Content-Type": "application/json" },
          }),
        ),
      ),
    );
    const client = new QueryClient({
      defaultOptions: { queries: { retry: false } },
    });

    render(
      <QueryClientProvider client={client}>
        <EditorialProposalCard
          subjectId="subject-1"
          occurrenceId={anchorId}
          proposalId="proposal-diagram"
          anchorText="Le loader télécharge le payload puis lance son exécution."
        />
      </QueryClientProvider>,
    );

    expect(
      await screen.findByRole("region", { name: "Comparaison du diagramme" }),
    ).toBeVisible();
    expect(
      screen.getAllByText(
        "Le loader télécharge le payload puis lance son exécution.",
      ),
    ).toHaveLength(2);
    expect(screen.getByText("Flux documenté")).toBeVisible();
    expect(screen.getByText("Loader → Payload (downloads)")).toBeVisible();
    expect(screen.getByText("Payload → Execution (starts)")).toBeVisible();
    expect(screen.getByText("Emplacement proposé ·")).toBeVisible();
    fireEvent.click(screen.getByText("Preuves du diagramme"));
    expect(screen.getAllByText(evidenceKey)).toHaveLength(2);
    expect(
      screen.getAllByText(`Source ${sourceDocumentId} · fact`),
    ).toHaveLength(2);
  });

  it("makes a structured enrichment patch inspectable in the details", async () => {
    const proposal = {
      id: "proposal-2",
      subject_id: "subject-1",
      production_run_id: "run-1",
      occurrence_id: "occurrence-1",
      thread_id: "thread-1",
      state: "proposed",
      state_version: 1,
      operation: "rewrite_paragraph",
      base_artifact_id: "artifact-1",
      base_artifact_version: 4,
      base_canonical_sha256: "a".repeat(64),
      base_text: "Texte actuel synthétique",
      patch_sha256: "b".repeat(64),
      patch: {
        schema_version: "editorial-patch-v1",
        operation: "rewrite_paragraph",
        target: { kind: "paragraph" },
        target_id: "target-1",
        occurrence_id: "occurrence-1",
        before_hash: "c".repeat(64),
        enrichment_patch: { text: "Paragraphe proposé synthétique" },
        rationale: "Raison synthétique",
      },
      diagnostics: {},
      created_at: "2026-11-19T12:00:00Z",
    };
    vi.stubGlobal(
      "fetch",
      vi.fn<typeof fetch>(() =>
        Promise.resolve(
          new Response(JSON.stringify(proposal), {
            status: 200,
            headers: { "Content-Type": "application/json" },
          }),
        ),
      ),
    );
    const client = new QueryClient({
      defaultOptions: { queries: { retry: false } },
    });

    render(
      <QueryClientProvider client={client}>
        <EditorialProposalCard
          subjectId="subject-1"
          occurrenceId="occurrence-1"
          proposalId="proposal-2"
        />
      </QueryClientProvider>,
    );

    expect(
      await screen.findByText("Patch éditorial typé disponible."),
    ).toBeVisible();
    fireEvent.click(screen.getByText("Détails de la proposition"));
    expect(screen.getByLabelText("Patch éditorial typé")).toHaveTextContent(
      "Paragraphe proposé synthétique",
    );
  });

  it("shows precise diagram refusal reasons and technical codes", async () => {
    const proposal = {
      id: "proposal-refused",
      subject_id: "subject-1",
      production_run_id: "run-1",
      occurrence_id: "occurrence-1",
      thread_id: "thread-1",
      state: "refused",
      state_version: 1,
      operation: "create_diagram",
      base_artifact_id: "artifact-1",
      base_artifact_version: 4,
      base_canonical_sha256: "a".repeat(64),
      base_text: null,
      patch_sha256: null,
      patch: null,
      diagnostics: {
        code: "revision_not_applicable",
        reason: "diagram_validation_rejected",
        rejections: [
          "editorial_enrichment_unknown_evidence",
          "editorial_enrichment_diagram_trivial",
          "revision_patch_shape_invalid",
          "future_diagram_validator_code",
        ],
      },
      created_at: "2026-11-19T12:00:00Z",
    };
    vi.stubGlobal(
      "fetch",
      vi.fn<typeof fetch>(() =>
        Promise.resolve(
          new Response(JSON.stringify(proposal), {
            status: 200,
            headers: { "Content-Type": "application/json" },
          }),
        ),
      ),
    );
    const client = new QueryClient({
      defaultOptions: { queries: { retry: false } },
    });

    render(
      <QueryClientProvider client={client}>
        <EditorialProposalCard
          subjectId="subject-1"
          occurrenceId="occurrence-1"
          proposalId="proposal-refused"
        />
      </QueryClientProvider>,
    );

    expect(await screen.findByText("Refus Bridge")).toBeVisible();
    expect(
      screen.getByText("La validation du diagramme a échoué."),
    ).toBeVisible();
    expect(
      screen.getByText(
        "Un identifiant de preuve cité n’existe pas dans les preuves admises.",
      ),
    ).toBeVisible();
    expect(
      screen.getByText(
        "Le validateur a jugé le diagramme trivial ou redondant avec une assertion existante.",
      ),
    ).toBeVisible();
    expect(
      screen.queryByText(
        "Les données disponibles ne permettent pas de proposer cette révision.",
      ),
    ).toBeNull();
    expect(
      screen.queryByRole("button", { name: "Régénérer avec Bridge" }),
    ).toBeNull();
    fireEvent.click(screen.getByText("Détails techniques"));
    expect(screen.getByText("future_diagram_validator_code")).toBeVisible();
  });

  it("lists unsupported values for a refused text rewrite", async () => {
    const proposal = {
      id: "proposal-unadmitted-text",
      subject_id: "subject-1",
      production_run_id: "run-1",
      occurrence_id: "occurrence-1",
      thread_id: "thread-1",
      origin: "bridge_draft",
      state: "needs_review",
      state_version: 1,
      operation: "rewrite_paragraph",
      base_artifact_id: "artifact-1",
      base_artifact_version: 4,
      base_canonical_sha256: "a".repeat(64),
      base_text: "Texte actuel",
      patch_sha256: "b".repeat(64),
      patch: null,
      diagnostics: {
        code: "manual_edit_new_fact_unadmitted",
        unsupported_literals: [
          { kind: "ipv4", value: "203.0.113.8", start: 0, end: 10 },
        ],
      },
      created_at: "2026-11-19T12:00:00Z",
    };
    vi.stubGlobal(
      "fetch",
      vi.fn<typeof fetch>(() =>
        Promise.resolve(
          new Response(JSON.stringify(proposal), {
            status: 200,
            headers: { "Content-Type": "application/json" },
          }),
        ),
      ),
    );
    const client = new QueryClient({
      defaultOptions: { queries: { retry: false } },
    });

    render(
      <QueryClientProvider client={client}>
        <EditorialProposalCard
          subjectId="subject-1"
          occurrenceId="occurrence-1"
          proposalId="proposal-unadmitted-text"
        />
      </QueryClientProvider>,
    );

    expect(
      await screen.findByText(
        "Une valeur technique de la proposition n’est pas étayée par les preuves admises.",
      ),
    ).toBeVisible();
    expect(screen.getByText(/Valeurs non étayées/)).toHaveTextContent(
      "203.0.113.8",
    );
  });

  it("prefills a regeneration message only when a callback is provided", async () => {
    const proposal = {
      id: "proposal-regeneration",
      subject_id: "subject-1",
      production_run_id: "run-1",
      occurrence_id: "occurrence-1",
      thread_id: "thread-1",
      origin: "bridge_draft",
      state: "refused",
      state_version: 1,
      operation: "create_diagram",
      base_artifact_id: "artifact-1",
      base_artifact_version: 4,
      base_canonical_sha256: "a".repeat(64),
      base_text: null,
      patch_sha256: null,
      patch: null,
      diagnostics: {
        code: "revision_not_applicable",
        reason: "diagram_purpose_missing",
      },
      created_at: "2026-11-19T12:00:00Z",
    };
    vi.stubGlobal(
      "fetch",
      vi.fn<typeof fetch>(() =>
        Promise.resolve(
          new Response(JSON.stringify(proposal), {
            status: 200,
            headers: { "Content-Type": "application/json" },
          }),
        ),
      ),
    );
    const client = new QueryClient({
      defaultOptions: { queries: { retry: false } },
    });
    const onRequestRegeneration = vi.fn();

    render(
      <QueryClientProvider client={client}>
        <EditorialProposalCard
          subjectId="subject-1"
          occurrenceId="occurrence-1"
          proposalId="proposal-regeneration"
          onRequestRegeneration={onRequestRegeneration}
        />
      </QueryClientProvider>,
    );

    expect(
      await screen.findByText(
        "Le diagramme n’explique pas le but analytique qu’il doit servir.",
      ),
    ).toBeVisible();
    expect(
      screen.getByText("Préremplit un message modifiable ; rien n’est envoyé."),
    ).toBeVisible();
    fireEvent.click(
      screen.getByRole("button", { name: "Régénérer avec Bridge" }),
    );
    expect(onRequestRegeneration).toHaveBeenCalledTimes(1);
    expect(onRequestRegeneration.mock.calls[0]?.[0]).toContain(
      "Ajoute la question, les données disponibles et les références réellement utilisées par le graphe.",
    );
  });

  it("explains needs-review diagnostics even when a patch is present", async () => {
    const proposal = {
      id: "proposal-needs-review",
      subject_id: "subject-1",
      production_run_id: "run-1",
      occurrence_id: "occurrence-1",
      thread_id: "thread-1",
      origin: "bridge_draft",
      state: "needs_review",
      state_version: 1,
      operation: "rewrite_title",
      base_artifact_id: "artifact-1",
      base_artifact_version: 4,
      base_canonical_sha256: "a".repeat(64),
      base_text: "Titre actuel",
      patch_sha256: "b".repeat(64),
      patch: {
        schema_version: "editorial-patch-v1",
        operation: "rewrite_title",
        target: { kind: "title" },
        target_id: "target-1",
        occurrence_id: "occurrence-1",
        before_hash: "c".repeat(64),
        after: "Titre proposé",
        rationale: "Raison synthétique",
      },
      diagnostics: {
        code: "revision_wire_invalid",
        validator_code: "editorial_enrichment_table_ioc_republication",
      },
      created_at: "2026-11-19T12:00:00Z",
    };
    vi.stubGlobal(
      "fetch",
      vi.fn<typeof fetch>(() =>
        Promise.resolve(
          new Response(JSON.stringify(proposal), {
            status: 200,
            headers: { "Content-Type": "application/json" },
          }),
        ),
      ),
    );
    const client = new QueryClient({
      defaultOptions: { queries: { retry: false } },
    });

    render(
      <QueryClientProvider client={client}>
        <EditorialProposalCard
          subjectId="subject-1"
          occurrenceId="occurrence-1"
          proposalId="proposal-needs-review"
        />
      </QueryClientProvider>,
    );

    expect(await screen.findByRole("alert")).toHaveTextContent(
      "La proposition doit être corrigée avant son utilisation.",
    );
    expect(
      screen.getByText(
        "Le tableau republie des indicateurs de compromission d’une manière interdite.",
      ),
    ).toBeVisible();
    expect(screen.getByText("Titre proposé")).toBeVisible();
  });

  it("shows the precise no-proof refusal instead of generic copy", async () => {
    const proposal = {
      id: "proposal-unproven-chart",
      subject_id: "subject-1",
      production_run_id: "run-1",
      occurrence_id: "occurrence-1",
      thread_id: "thread-1",
      state: "refused",
      state_version: 1,
      operation: "rewrite_chart",
      base_artifact_id: "artifact-1",
      base_artifact_version: 4,
      base_canonical_sha256: "a".repeat(64),
      base_text: null,
      patch_sha256: null,
      patch: null,
      diagnostics: { code: "bar_chart_value_not_evidenced" },
      created_at: "2026-11-19T12:00:00Z",
    };
    vi.stubGlobal(
      "fetch",
      vi.fn<typeof fetch>(() =>
        Promise.resolve(
          new Response(JSON.stringify(proposal), {
            status: 200,
            headers: { "Content-Type": "application/json" },
          }),
        ),
      ),
    );
    const client = new QueryClient({
      defaultOptions: { queries: { retry: false } },
    });

    render(
      <QueryClientProvider client={client}>
        <EditorialProposalCard
          subjectId="subject-1"
          occurrenceId="occurrence-1"
          proposalId="proposal-unproven-chart"
        />
      </QueryClientProvider>,
    );

    expect(
      await screen.findByText(
        "Une valeur du graphique n’est pas étayée par un enregistrement de preuve admis.",
      ),
    ).toBeVisible();
    expect(
      screen.queryByText(
        "Le Bridge n’a pas produit de proposition exploitable.",
      ),
    ).toBeNull();
  });

  it("rejects a proposal with its state version and patch hash", async () => {
    const proposal = {
      id: "proposal-reject",
      subject_id: "subject-1",
      production_run_id: "run-1",
      occurrence_id: "occurrence-1",
      thread_id: "thread-1",
      state: "proposed",
      state_version: 3,
      operation: "rewrite_paragraph",
      base_artifact_id: "artifact-1",
      base_artifact_version: 4,
      base_canonical_sha256: "a".repeat(64),
      base_text: "Paragraphe actuel",
      patch_sha256: "b".repeat(64),
      patch: {
        schema_version: "editorial-patch-v1",
        operation: "rewrite_paragraph",
        target: { kind: "paragraph" },
        target_id: "target-1",
        occurrence_id: "occurrence-1",
        before_hash: "c".repeat(64),
        after: "Paragraphe proposé",
        rationale: "Raison synthétique",
      },
      diagnostics: {},
      created_at: "2026-11-19T12:00:00Z",
    };
    let currentState = "proposed";
    const fetchMock = vi.fn<typeof fetch>((input, init) => {
      const url = input instanceof Request ? input.url : String(input);
      if (init?.method === "POST") {
        const idempotencyKey = new Headers(init.headers).get("Idempotency-Key");
        expect(idempotencyKey).toMatch(/^[A-Za-z0-9_-]{16,128}$/);
        expect(init.body).toBe(
          JSON.stringify({
            expected_state_version: 3,
            patch_sha256: "b".repeat(64),
          }),
        );
        expect(url).toContain("/proposals/proposal-reject/reject");
        currentState = "rejected";
        return Promise.resolve(
          new Response(
            JSON.stringify({
              id: "proposal-reject",
              state: "rejected",
              state_version: 4,
            }),
            { status: 200, headers: { "Content-Type": "application/json" } },
          ),
        );
      }
      return Promise.resolve(
        new Response(JSON.stringify({ ...proposal, state: currentState }), {
          status: 200,
          headers: { "Content-Type": "application/json" },
        }),
      );
    });
    vi.stubGlobal("fetch", fetchMock);
    const client = new QueryClient({
      defaultOptions: { queries: { retry: false } },
    });

    render(
      <QueryClientProvider client={client}>
        <EditorialProposalCard
          subjectId="subject-1"
          occurrenceId="occurrence-1"
          proposalId="proposal-reject"
        />
      </QueryClientProvider>,
    );

    fireEvent.click(await screen.findByRole("button", { name: "Rejeter" }));

    expect(await screen.findByText("Rejetée")).toBeVisible();
    expect(screen.queryByRole("button", { name: "Rejeter" })).toBeNull();
    expect(screen.queryByRole("button", { name: "Accepter" })).toBeNull();
  });

  it("accepts through the API layer, keeps focus, and invalidates workspace, thread, and sibling proposals", async () => {
    const proposal = {
      id: "proposal-accept",
      subject_id: "subject-1",
      production_run_id: "run-1",
      occurrence_id: "occurrence-1",
      thread_id: "thread-1",
      state: "proposed",
      state_version: 3,
      operation: "rewrite_paragraph",
      base_artifact_id: "artifact-1",
      base_artifact_version: 4,
      base_canonical_sha256: "a".repeat(64),
      base_text: "Paragraphe actuel",
      patch_sha256: "b".repeat(64),
      patch: {
        schema_version: "editorial-patch-v1",
        operation: "rewrite_paragraph",
        target: { kind: "paragraph" },
        target_id: "target-1",
        occurrence_id: "occurrence-1",
        before_hash: "c".repeat(64),
        after: "Paragraphe proposé",
        rationale: "Raison synthétique",
      },
      diagnostics: {},
      created_at: "2026-11-19T12:00:00Z",
    };
    let currentState = "proposed";
    let decisionCalls = 0;
    let resolveAcceptance: (response: Response) => void = () => undefined;
    const pendingAcceptance = new Promise<Response>((resolve) => {
      resolveAcceptance = resolve;
    });
    const fetchMock = vi.fn<typeof fetch>((input, init) => {
      const url = input instanceof Request ? input.url : String(input);
      if (init?.method === "POST") {
        decisionCalls += 1;
        expect(url).toContain("/proposals/proposal-accept/accept");
        expect(new Headers(init.headers).get("Idempotency-Key")).toMatch(
          /^[A-Za-z0-9_-]{16,128}$/,
        );
        expect(init.body).toBe(
          JSON.stringify({
            expected_state_version: 3,
            patch_sha256: "b".repeat(64),
          }),
        );
        currentState = "accepted";
        return pendingAcceptance;
      }
      return Promise.resolve(
        new Response(JSON.stringify({ ...proposal, state: currentState }), {
          status: 200,
          headers: { "Content-Type": "application/json" },
        }),
      );
    });
    vi.stubGlobal("fetch", fetchMock);
    const client = new QueryClient({
      defaultOptions: { queries: { retry: false } },
    });
    const invalidate = vi.spyOn(client, "invalidateQueries");

    render(
      <QueryClientProvider client={client}>
        <EditorialProposalCard
          subjectId="subject-1"
          occurrenceId="occurrence-1"
          proposalId="proposal-accept"
        />
      </QueryClientProvider>,
    );

    const acceptButton = await screen.findByRole("button", {
      name: "Accepter",
    });
    acceptButton.focus();
    fireEvent.click(acceptButton);

    expect(
      await screen.findByRole("button", { name: "Acceptation en cours…" }),
    ).toBeVisible();
    const rejectButton = screen.getByRole("button", { name: "Rejeter" });
    expect(rejectButton).toBeDisabled();
    fireEvent.click(rejectButton);
    expect(decisionCalls).toBe(1);
    resolveAcceptance(
      new Response(
        JSON.stringify({
          id: "proposal-accept",
          state: "accepted",
          state_version: 4,
          artifact_id: "artifact-2",
          artifact_version: 5,
          snapshot_id: "snapshot-2",
          impact_id: "impact-1",
          impact_state: "pending",
        }),
        { status: 200, headers: { "Content-Type": "application/json" } },
      ),
    );
    expect(
      await screen.findByRole("button", { name: "Acceptée" }),
    ).toBeVisible();
    expect(document.activeElement).toBe(acceptButton);
    expect(invalidate).toHaveBeenCalledWith({
      queryKey: editorialWorkspaceQueryKeys.snapshot("subject-1"),
    });
    expect(invalidate).toHaveBeenCalledWith({
      queryKey: editorialWorkspaceQueryKeys.threadsForOccurrence(
        "subject-1",
        "occurrence-1",
      ),
    });
    expect(invalidate).toHaveBeenCalledWith({
      queryKey: editorialWorkspaceQueryKeys.proposalsForOccurrence(
        "subject-1",
        "occurrence-1",
      ),
    });
  });

  it("locks acceptance while rejection is pending", async () => {
    const proposal = {
      id: "proposal-reject-pending",
      subject_id: "subject-1",
      production_run_id: "run-1",
      occurrence_id: "occurrence-1",
      thread_id: "thread-1",
      state: "proposed",
      state_version: 1,
      operation: "rewrite_paragraph",
      base_artifact_id: "artifact-1",
      base_artifact_version: 4,
      base_canonical_sha256: "a".repeat(64),
      base_text: "Paragraphe actuel",
      patch_sha256: "b".repeat(64),
      patch: {
        schema_version: "editorial-patch-v1",
        operation: "rewrite_paragraph",
        target: { kind: "paragraph" },
        target_id: "target-1",
        occurrence_id: "occurrence-1",
        before_hash: "c".repeat(64),
        after: "Paragraphe proposé",
        rationale: "Raison synthétique",
      },
      diagnostics: {},
      created_at: "2026-11-19T12:00:00Z",
    };
    let acceptCalls = 0;
    let currentState = "proposed";
    let resolveRejection: (response: Response) => void = () => undefined;
    const pendingRejection = new Promise<Response>((resolve) => {
      resolveRejection = resolve;
    });
    const fetchMock = vi.fn<typeof fetch>((input, init) => {
      const url = input instanceof Request ? input.url : String(input);
      if (init?.method === "POST" && url.endsWith("/reject")) {
        return pendingRejection;
      }
      if (init?.method === "POST") {
        acceptCalls += 1;
        return Promise.resolve(
          new Response(
            JSON.stringify({
              detail: { code: "proposal_state_conflict", message: "Conflit." },
            }),
            { status: 409, headers: { "Content-Type": "application/json" } },
          ),
        );
      }
      return Promise.resolve(
        new Response(JSON.stringify({ ...proposal, state: currentState }), {
          status: 200,
          headers: { "Content-Type": "application/json" },
        }),
      );
    });
    vi.stubGlobal("fetch", fetchMock);
    const client = new QueryClient({
      defaultOptions: { queries: { retry: false } },
    });

    render(
      <QueryClientProvider client={client}>
        <EditorialProposalCard
          subjectId="subject-1"
          occurrenceId="occurrence-1"
          proposalId="proposal-reject-pending"
        />
      </QueryClientProvider>,
    );

    fireEvent.click(await screen.findByRole("button", { name: "Rejeter" }));

    expect(await screen.findByText("Rejet en cours…")).toBeVisible();
    const acceptButton = screen.getByRole("button", { name: "Accepter" });
    expect(acceptButton).toBeDisabled();
    expect(screen.getByRole("button", { name: "Rejeter" })).toBeDisabled();
    fireEvent.click(acceptButton);
    expect(acceptCalls).toBe(0);

    currentState = "rejected";
    resolveRejection(
      new Response(
        JSON.stringify({
          id: proposal.id,
          state: "rejected",
          state_version: 2,
        }),
        { status: 200, headers: { "Content-Type": "application/json" } },
      ),
    );
    expect(await screen.findByText("Rejetée")).toBeVisible();
    expect(acceptCalls).toBe(0);
  });

  it("shows a safe French conflict recovery path after a stale acceptance", async () => {
    const proposal = {
      id: "proposal-stale",
      subject_id: "subject-1",
      production_run_id: "run-1",
      occurrence_id: "occurrence-1",
      thread_id: "thread-1",
      state: "proposed",
      state_version: 1,
      operation: "rewrite_paragraph",
      base_artifact_id: "artifact-1",
      base_artifact_version: 4,
      base_canonical_sha256: "a".repeat(64),
      base_text: "Paragraphe actuel",
      patch_sha256: "b".repeat(64),
      patch: {
        schema_version: "editorial-patch-v1",
        operation: "rewrite_paragraph",
        target: { kind: "paragraph" },
        target_id: "target-1",
        occurrence_id: "occurrence-1",
        before_hash: "c".repeat(64),
        after: "Paragraphe proposé",
        rationale: "Raison synthétique",
      },
      diagnostics: {},
      created_at: "2026-11-19T12:00:00Z",
    };
    vi.stubGlobal(
      "fetch",
      vi.fn<typeof fetch>((_input, init) =>
        Promise.resolve(
          init?.method === "POST"
            ? new Response(
                JSON.stringify({
                  detail: {
                    code: "proposal_base_stale",
                    message:
                      "Cette proposition repose sur une version qui a changé. Elle n’a pas été appliquée. Actualisez le document, puis comparez et formulez une nouvelle proposition.",
                  },
                }),
                {
                  status: 409,
                  headers: { "Content-Type": "application/json" },
                },
              )
            : new Response(JSON.stringify(proposal), {
                status: 200,
                headers: { "Content-Type": "application/json" },
              }),
        ),
      ),
    );
    const client = new QueryClient({
      defaultOptions: { queries: { retry: false } },
    });
    const requestVariant = vi.fn();

    render(
      <QueryClientProvider client={client}>
        <EditorialProposalCard
          subjectId="subject-1"
          occurrenceId="occurrence-1"
          proposalId="proposal-stale"
          onRequestVariant={requestVariant}
        />
      </QueryClientProvider>,
    );

    fireEvent.click(await screen.findByRole("button", { name: "Accepter" }));

    expect(
      await screen.findByText(
        "Cette proposition repose sur une version qui a changé. Elle n’a pas été appliquée. Actualisez le document, puis comparez et formulez une nouvelle proposition.",
      ),
    ).toBeVisible();
    fireEvent.click(
      screen.getByRole("button", { name: "Demander une variante" }),
    );
    expect(requestVariant).toHaveBeenCalledOnce();
    expect(
      screen.getByRole("button", { name: "Comparer à nouveau" }),
    ).toBeVisible();
  });
});

describe("EditorialProposalCard text proposal contract", () => {
  const textProposal = {
    id: "proposal-text",
    subject_id: "subject-1",
    production_run_id: "run-1",
    occurrence_id: "occurrence-1",
    thread_id: "thread-1",
    origin: "bridge_draft",
    state: "proposed",
    state_version: 1,
    operation: "rewrite_paragraph",
    base_artifact_id: "artifact-1",
    base_artifact_version: 4,
    base_canonical_sha256: "a".repeat(64),
    base_text: "Paragraphe canonique actuel.",
    patch_sha256: "b".repeat(64),
    patch: {
      schema_version: "editorial-patch-v1",
      operation: "rewrite_paragraph",
      target: { block_id: "occurrence-1" },
      target_id: "target-1",
      occurrence_id: "occurrence-1",
      before_hash: "c".repeat(64),
      after: "Paragraphe proposé.",
      rationale: "Justification synthétique.",
      evidence_refs: [
        {
          source_document_id: "11111111-1111-4111-8111-111111111111",
          kind: "fact",
          evidence_key: "d".repeat(64),
        },
      ],
    },
    diagnostics: {},
    created_at: "2026-11-19T12:00:00Z",
  };

  function renderCard(
    onRequestVariant?: () => void,
    onStateChange?: (id: string, state: string) => void,
  ) {
    vi.stubGlobal(
      "fetch",
      vi.fn<typeof fetch>(() =>
        Promise.resolve(
          new Response(JSON.stringify(textProposal), {
            status: 200,
            headers: { "Content-Type": "application/json" },
          }),
        ),
      ),
    );
    const client = new QueryClient({
      defaultOptions: { queries: { retry: false } },
    });
    render(
      <QueryClientProvider client={client}>
        <EditorialProposalCard
          subjectId="subject-1"
          occurrenceId="occurrence-1"
          proposalId="proposal-text"
          anchorText="Paragraphe canonique sélectionné."
          onRequestVariant={onRequestVariant}
          onStateChange={onStateChange}
        />
      </QueryClientProvider>,
    );
  }

  it("shows the target block, reference version, current/proposed text, justification and evidence", async () => {
    renderCard();
    await screen.findByText("Paragraphe proposé.");
    expect(
      document.querySelector(".editorial-proposal-card__target"),
    ).toHaveTextContent("Bloc ciblé · Paragraphe canonique sélectionné.");
    expect(screen.getByText("Base canonique · version 4")).toBeVisible();
    expect(screen.getByText("Paragraphe canonique actuel.")).toBeVisible();
    expect(screen.getByText("Paragraphe proposé.")).toBeVisible();
    expect(
      document.querySelector(".editorial-proposal-card__rationale"),
    ).toHaveTextContent("Justification · Justification synthétique.");
    fireEvent.click(screen.getByText("Preuves concernées"));
    expect(
      document.querySelector(".editorial-proposal-card__text-evidence li"),
    ).toHaveTextContent("Source 11111111-1111-4111-8111-111111111111 · fact");
  });

  it("offers Demander une variante on an active proposal and reports its state", async () => {
    const onRequestVariant = vi.fn();
    const onStateChange = vi.fn();
    renderCard(onRequestVariant, onStateChange);
    fireEvent.click(
      await screen.findByRole("button", { name: "Demander une variante" }),
    );
    expect(onRequestVariant).toHaveBeenCalledTimes(1);
    await waitFor(() =>
      expect(onStateChange).toHaveBeenCalledWith("proposal-text", "proposed"),
    );
  });

  it("keeps the stale decision commands visible and disabled with the reason", async () => {
    vi.stubGlobal(
      "fetch",
      vi.fn<typeof fetch>(() =>
        Promise.resolve(
          new Response(JSON.stringify({ ...textProposal, state: "stale" }), {
            status: 200,
            headers: { "Content-Type": "application/json" },
          }),
        ),
      ),
    );
    const client = new QueryClient({
      defaultOptions: { queries: { retry: false } },
    });
    render(
      <QueryClientProvider client={client}>
        <EditorialProposalCard
          subjectId="subject-1"
          occurrenceId="occurrence-1"
          proposalId="proposal-text"
        />
      </QueryClientProvider>,
    );

    const accept = await screen.findByRole("button", { name: "Accepter" });
    expect(accept).toHaveAttribute("aria-disabled", "true");
    const reject = screen.getByRole("button", { name: "Rejeter" });
    expect(reject).toBeDisabled();
    const reason = screen.getByText(
      /Cette proposition repose sur une version qui a changé/,
    );
    expect(reason).toBeVisible();
    expect(accept.closest(".editorial-proposal-card__actions")).toHaveAttribute(
      "aria-describedby",
      reason.id,
    );
  });
});
