import { describe, expect, it } from "vitest";

import {
  explainProposalDiagnostics,
  proposalDiagnosticCodes,
  unsupportedLiteralDiagnosticValues,
} from "./editorialRefusalDetail";

describe("explainProposalDiagnostics", () => {
  it("shows validated unsupported values and text-specific copy for text rewrites", () => {
    const diagnostics = {
      code: "manual_edit_new_fact_unadmitted",
      unsupported_literals: [
        { kind: "ipv4", value: "203.0.113.4", start: 8, end: 19 },
        { kind: "invalid", value: "ignored", start: null, end: null },
      ],
    };

    const explanation = explainProposalDiagnostics(
      diagnostics,
      "rewrite_paragraph",
    );

    expect(explanation.problems[0]?.text).toContain(
      "Une valeur technique de la proposition n’est pas étayée",
    );
    expect(unsupportedLiteralDiagnosticValues(diagnostics)).toEqual([
      "203.0.113.4",
    ]);
    expect(explainProposalDiagnostics(diagnostics).problems[0]?.text).toContain(
      "Une ligne du tableau",
    );
  });

  it("explains diagram refusals and includes each rejection in the Bridge draft", () => {
    const explanation = explainProposalDiagnostics({
      code: "revision_not_applicable",
      reason: "diagram_validation_rejected",
      rejections: [
        "editorial_enrichment_unknown_evidence",
        "editorial_enrichment_diagram_trivial",
        "revision_patch_shape_invalid",
      ],
    });

    expect(explanation.headline).toBe(
      "La proposition doit être corrigée avant son utilisation.",
    );
    expect(explanation.problems.map(({ code }) => code)).toEqual([
      "diagram_validation_rejected",
      "editorial_enrichment_unknown_evidence",
      "editorial_enrichment_diagram_trivial",
      "revision_patch_shape_invalid",
    ]);
    expect(explanation.problems[1]?.text).toBe(
      "Un identifiant de preuve cité n’existe pas dans les preuves admises.",
    );
    expect(explanation.problems[2]?.text).toContain("diagramme trivial");
    expect(explanation.problems[3]?.text).toContain("forme JSON");
    expect(
      explanation.problems.every((problem) => problem.correction.length > 0),
    ).toBe(true);
    expect(explanation.regenerationMessage).toContain(
      "Ta proposition précédente a rencontré ces problèmes :",
    );
    expect(explanation.regenerationMessage).toContain(
      "sans ajouter de fait non étayé, en n’utilisant que les identifiants de preuve fournis.",
    );
  });

  it("explains table review from its validator code", () => {
    const explanation = explainProposalDiagnostics({
      code: "revision_wire_invalid",
      validator_code: "editorial_enrichment_table_ioc_republication",
      frame: "ignored diagnostic frame",
    });

    expect(explanation.problems.map(({ code }) => code)).toEqual([
      "revision_wire_invalid",
      "editorial_enrichment_table_ioc_republication",
    ]);
    expect(explanation.problems[1]?.text).toContain(
      "indicateurs de compromission",
    );
    expect(explanation.regenerationMessage).toContain(
      "Retire les indicateurs de compromission du tableau",
    );
  });

  it("explains bar-chart validation and planner context", () => {
    const explanation = explainProposalDiagnostics({
      code: "bar_chart_insufficient_data",
      reason_code: "bar_chart_value_missing",
      field: "points[2].value",
      point_index: 2,
    });

    expect(explanation.problems.map(({ code }) => code)).toEqual([
      "bar_chart_insufficient_data",
      "bar_chart_value_missing",
    ]);
    expect(explanation.problems[1]?.text).toContain("points[2].value");
    expect(explanation.problems[1]?.text).toContain("point 2");
    expect(explanation.regenerationMessage).toContain(
      "Ajoute pour chaque point une valeur présente dans une preuve admise.",
    );
  });

  it.each([
    {
      reason: "bar_chart_no_points",
      point_indexes: [],
      missing: [],
      rejections: [],
      expected: "Le graphique ne contient aucun point.",
    },
    {
      reason: "bar_chart_value_missing",
      point_indexes: [1],
      missing: ["value"],
      rejections: [],
      expected: "Le point 2 du graphique n’a pas de valeur.",
    },
    {
      reason: "bar_chart_value_not_evidenced",
      point_indexes: [2],
      missing: ["evidence"],
      rejections: [],
      expected: "La valeur du point 3 n’est pas étayée par une preuve admise.",
    },
    {
      reason: "bar_chart_value_not_finite",
      point_indexes: [0, 1, 2, 3, 4],
      missing: ["value"],
      rejections: [],
      expected:
        "Les valeurs des points 1, 2, 3 et 2 autres ne sont pas des nombres finis exploitables.",
    },
    {
      reason: "bar_chart_unit_missing",
      point_indexes: [],
      missing: ["unit"],
      rejections: [],
      expected: "Aucune unité n’est indiquée pour le graphique.",
    },
    {
      reason: "bar_chart_dropped_by_validation",
      point_indexes: [2],
      missing: ["value", "evidence"],
      rejections: ["bar_chart_value_missing", "bar_chart_value_not_evidenced"],
      expected:
        "Le graphique a été retiré par la validation (le point 3 du graphique n’a pas de valeur ; la valeur du point 3 n’est pas étayée par une preuve admise).",
    },
  ])(
    "explains structured chart refusal: $reason",
    ({ reason, point_indexes, missing, rejections, expected }) => {
      const correction =
        "Régénère le graphique en donnant une valeur chiffrée et l’unité pour chaque point, chacune appuyée par un identifiant de preuve admis, sinon propose plutôt un tableau.";
      const explanation = explainProposalDiagnostics({
        code: "bar_chart_insufficient_data",
        reason,
        point_indexes,
        missing,
        rejections,
      });

      expect(explanation.problems).toHaveLength(1);
      expect(explanation.problems[0]?.code).toBe(reason);
      expect(explanation.problems[0]?.text).toBe(expected);
      expect(explanation.problems[0]?.correction).toBe(correction);
      expect(explanation.regenerationMessage).toContain(expected);
      expect(explanation.regenerationMessage).toContain(correction);
    },
  );

  it("keeps the legacy chart copy when structured refusal fields are absent", () => {
    const explanation = explainProposalDiagnostics({
      code: "bar_chart_insufficient_data",
      reason_code: "bar_chart_value_missing",
    });

    expect(explanation.problems.map(({ code }) => code)).toEqual([
      "bar_chart_insufficient_data",
      "bar_chart_value_missing",
    ]);
    expect(explanation.problems[0]?.text).toBe(
      "Les preuves admises ne contiennent pas assez de données quantitatives pour construire ce graphique.",
    );
    expect(explanation.problems[1]?.text).toBe(
      "Au moins un point du graphique ne contient pas de valeur.",
    );
  });

  it("maps every code from the closed refusal inventory", () => {
    const codes = [
      "revision_not_applicable",
      "diagram_target_invalid",
      "diagram_validation_rejected",
      "diagram_dropped_by_validation",
      "diagram_purpose_missing",
      "revision_patch_shape_invalid",
      "revision_extra_blocks_rejected",
      "revision_target_count_mismatch",
      "revision_stable_key_changed",
      "editorial_enrichment_unknown_evidence",
      "editorial_enrichment_output_invalid",
      "editorial_enrichment_unknown_technical_value",
      "editorial_enrichment_placement_invalid",
      "editorial_enrichment_diagram_trivial",
      "editorial_enrichment_table_ioc_republication",
      "plain_text_violation",
      "renderer_syntax_not_allowed_in_plain_editorial_text",
      "table_shape_invalid",
      "proposal_patch_invalid",
      "proposal_target_mismatch",
      "proposal_base_stale",
      "proposal_patch_too_large",
      "manual_edit_new_fact_unadmitted",
      "bar_chart_insufficient_data",
      "bar_chart_no_points",
      "bar_chart_dropped_by_validation",
      "bar_chart_value_not_evidenced",
      "bar_chart_value_missing",
      "bar_chart_unit_missing",
      "bar_chart_value_not_finite",
      "bar_chart_evidence_unadmitted",
      "bar_chart_purpose_evidence_missing",
      "bar_chart_purpose_evidence_unadmitted",
      "chart_purpose_evidence_not_used_by_points",
      "chart_kind_not_bar",
      "analytic_question_duplicate",
      "element_order_changed",
      "editorial_enrichment_chart_render_failed",
      "bar_chart_local_compilation_failed",
      "bar_chart_media_manifest_missing",
      "proposal_workspace_unavailable",
      "revision_wire_invalid",
      "revision_wire_duplicate_block",
      "revision_wire_duplicate_end",
      "revision_wire_data_after_end",
      "revision_wire_marker_invalid",
      "revision_wire_unexpected_text",
      "revision_wire_refusal_shape_invalid",
      "revision_refusal_code_invalid",
      "revision_refusal_reason_missing",
      "revision_wire_missing_block",
      "revision_wire_shape_invalid",
      "revision_wire_action_invalid",
      "revision_wire_hash_invalid",
      "revision_wire_rationale_missing",
      "revision_wire_after_invalid",
      "revision_wire_after_shape_invalid",
      "revision_wire_end_missing",
      "revision_wire_markup_forbidden",
      "proposal_operation_unsupported",
      "enrichment_revision_patch_invalid",
      "enrichment_element_not_found",
      "enrichment_element_kind_mismatch",
      "enrichment_target_stale",
      "enrichment_placement_changed",
      "editorial_anchor_stale",
      "enrichment_caption_invalid",
      "enrichment_revision_no_change",
      "editorial_caption_text_violation",
      "enrichment_move_anchor_invalid",
      "enrichment_order_invalid",
      "enrichment_order_group_unsupported",
      "enrichment_revision_unsupported_operation",
      "editorial_figure_not_found",
      "editorial_figure_not_eligible",
      "editorial_figure_not_changed",
      "brief_figure_limit_exceeded",
      "source_figure_inventory_limit_exceeded",
      "figure_catalog_unavailable",
      "proposal_base_unavailable",
      "editorial_read_only",
      "caption_required",
      "caption_too_long",
      "canonical_invariant",
      "evidence_pack_unavailable",
      "bar_chart_text_policy_violation",
      "diagram_evidence_unadmitted",
      "diagram_evidence_not_previously_admitted",
      "diagram_purpose_unsupported",
      "diagram_purpose_evidence_changed",
      "diagram_purpose_evidence_unadmitted",
      "diagram_purpose_evidence_not_used_by_graph",
      "diagram_text_policy_violation",
      "diagram_profile_and_caption_required",
    ];

    for (const code of codes) {
      const explanation = explainProposalDiagnostics({ code });
      expect(explanation.problems, code).toHaveLength(1);
      expect(explanation.problems[0]?.text, code).not.toContain(code);
      expect(explanation.problems[0]?.correction, code).toMatch(/[.!?]$/);
    }
  });

  it("uses a generic headline and preserves unknown raw codes", () => {
    const diagnostics = {
      code: "future_validator_failure",
      validator_code: "another_unknown_code",
      rejections: ["unknown_diagram_issue", 5],
    };
    const explanation = explainProposalDiagnostics(diagnostics);

    expect(explanation.headline).toBe(
      "Les données disponibles ne permettent pas de proposer cette révision.",
    );
    expect(explanation.problems).toEqual([]);
    expect(explanation.regenerationMessage).toBeNull();
    expect(proposalDiagnosticCodes(diagnostics)).toEqual([
      "future_validator_failure",
      "another_unknown_code",
      "unknown_diagram_issue",
    ]);
  });

  it("uses the generic headline when diagnostics are empty or malformed", () => {
    expect(explainProposalDiagnostics({})).toEqual({
      headline:
        "Les données disponibles ne permettent pas de proposer cette révision.",
      problems: [],
      regenerationMessage: null,
    });
    expect(
      explainProposalDiagnostics({
        code: 9,
        rejections: null,
        reason_code: {},
      }),
    ).toEqual({
      headline:
        "Les données disponibles ne permettent pas de proposer cette révision.",
      problems: [],
      regenerationMessage: null,
    });
  });
});
