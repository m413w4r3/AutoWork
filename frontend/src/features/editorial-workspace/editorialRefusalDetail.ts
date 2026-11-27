import { EDITORIAL_REFUSAL_MESSAGES } from "../../api/editorialRefusalCopy";
import { parseEditorialUnsupportedLiterals } from "../../api/editorialWorkspace";
import type { EditorialProposalOperation } from "../../api/editorialWorkspace";

export interface EditorialProposalDiagnosticProblem {
  code: string;
  text: string;
  correction: string;
}

export interface EditorialProposalDiagnosticExplanation {
  headline: string;
  problems: EditorialProposalDiagnosticProblem[];
  regenerationMessage: string | null;
}

interface DiagnosticCopy {
  text: string;
  correction: string;
}

const DIAGNOSTIC_COPY = {
  revision_not_applicable: {
    text: "Bridge n’a trouvé aucune révision applicable à la cible sélectionnée.",
    correction:
      "Propose une modification prise en charge pour cette cible en t’appuyant sur son état actuel.",
  },
  diagram_target_invalid: {
    text: "L’ancre, le type de cible ou la clé du diagramme ne correspond pas à l’emplacement demandé.",
    correction:
      "Régénère le diagramme après le paragraphe sélectionné avec une clé neuve.",
  },
  diagram_validation_rejected: {
    text: "La validation du diagramme a échoué.",
    correction:
      "Corrige chaque motif de rejet indiqué et réutilise uniquement les références de preuve admises.",
  },
  diagram_dropped_by_validation: {
    text: "Le validateur a retiré le diagramme proposé.",
    correction:
      "Régénère un diagramme complet qui respecte les contrôles indiqués.",
  },
  diagram_purpose_missing: {
    text: "Le diagramme n’explique pas le but analytique qu’il doit servir.",
    correction:
      "Ajoute la question, les données disponibles et les références réellement utilisées par le graphe.",
  },
  revision_patch_shape_invalid: {
    text: "Le patch ne respecte pas la forme JSON ou le schéma attendu.",
    correction:
      "Renvoie un patch EditorialEnrichmentProposalV1 complet et conforme au schéma demandé.",
  },
  revision_extra_blocks_rejected: {
    text: "La réponse contient des blocs d’annotations ou de besoins de ressources qui ne sont pas admis ici.",
    correction:
      "Fournis uniquement le diagramme ciblé, sans bloc d’annotations ni de besoins de ressources.",
  },
  revision_target_count_mismatch: {
    text: "Le nombre ou la famille des blocs proposés ne correspond pas à la cible attendue.",
    correction: "Fournis exactement un diagramme pour cette demande.",
  },
  revision_stable_key_changed: {
    text: "La clé stable du diagramme a changé au lieu de conserver celle de la cible.",
    correction: "Conserve exactement la clé de diagramme demandée.",
  },
  editorial_enrichment_unknown_evidence: {
    text: "Un identifiant de preuve cité n’existe pas dans les preuves admises.",
    correction:
      "Remplace cet identifiant par une référence de preuve fournie dans le contexte de la discussion.",
  },
  editorial_enrichment_output_invalid: {
    text: "La sortie ne respecte pas la forme attendue ou un invariant éditorial.",
    correction:
      "Corrige le champ signalé par le diagnostic et renvoie une sortie conforme aux invariants demandés.",
  },
  editorial_enrichment_unknown_technical_value: {
    text: "Une valeur technique proposée n’est pas étayée par les preuves admises.",
    correction:
      "Cite une observation admise qui porte explicitement cette valeur, ou retire-la.",
  },
  editorial_enrichment_placement_invalid: {
    text: "L’emplacement ou l’ancre éditoriale du contenu proposé n’est pas valide.",
    correction: "Utilise l’ancre éditoriale fournie pour cette insertion.",
  },
  editorial_enrichment_diagram_trivial: {
    text: "Le validateur a jugé le diagramme trivial ou redondant avec une assertion existante.",
    correction:
      "Représente plusieurs relations distinctes, chacune soutenue par les preuves admises.",
  },
  editorial_enrichment_table_ioc_republication: {
    text: "Le tableau republie des indicateurs de compromission d’une manière interdite.",
    correction:
      "Retire les indicateurs de compromission du tableau et conserve uniquement le contenu éditorial autorisé.",
  },
  plain_text_violation: {
    text: "Le texte contient du balisage ou un format de rendu interdit.",
    correction: "Remplace ce contenu par du texte brut.",
  },
  renderer_syntax_not_allowed_in_plain_editorial_text: {
    text: "Le texte éditorial contient une syntaxe de rendu qui n’est pas autorisée ici.",
    correction: "Retire la syntaxe de rendu et garde uniquement du texte brut.",
  },
  table_shape_invalid: {
    text: "Le tableau doit avoir au moins deux lignes de données et autant de cellules que d’en-têtes sur chaque ligne.",
    correction:
      "Ajoute au moins deux lignes de données et vérifie que chaque ligne a une cellule par en-tête.",
  },
  proposal_patch_invalid: {
    text: "Le patch proposé ne passe pas la validation éditoriale.",
    correction:
      "Corrige la structure et les invariants du patch, puis renvoie une proposition complète.",
  },
  proposal_target_mismatch: {
    text: "La cible du patch ne correspond pas au bloc ou à l’ancre sélectionnée.",
    correction:
      "Reprends la cible et l’ancre exactes de la proposition demandée.",
  },
  proposal_base_stale: {
    text: "La proposition repose sur une version du document qui a changé.",
    correction:
      "Recharge l’atelier et régénère la proposition depuis la version courante.",
  },
  proposal_patch_too_large: {
    text: "Le patch dépasse la taille maximale autorisée.",
    correction:
      "Réduis le patch à la seule modification nécessaire pour la cible.",
  },
  manual_edit_new_fact_unadmitted: {
    text: "Une ligne du tableau introduit un fait sans référence de preuve admise.",
    correction:
      "Associe chaque fait à un identifiant de preuve admis ou retire la ligne non étayée.",
  },
  bar_chart_insufficient_data: {
    text: "Les preuves admises ne contiennent pas assez de données quantitatives pour construire ce graphique.",
    correction:
      "Utilise uniquement des valeurs quantitatives présentes dans les preuves admises, ou propose un tableau descriptif.",
  },
  bar_chart_no_points: {
    text: "Le graphique ne contient aucun point.",
    correction:
      "Régénère le graphique en donnant une valeur chiffrée et l’unité pour chaque point, chacune appuyée par un identifiant de preuve admis, sinon propose plutôt un tableau.",
  },
  bar_chart_dropped_by_validation: {
    text: "Le graphique a été retiré par la validation.",
    correction:
      "Régénère le graphique en donnant une valeur chiffrée et l’unité pour chaque point, chacune appuyée par un identifiant de preuve admis, sinon propose plutôt un tableau.",
  },
  bar_chart_value_not_evidenced: {
    text: "Une valeur du graphique n’est pas étayée par un enregistrement de preuve admis.",
    correction:
      "Relie chaque valeur à l’enregistrement de preuve admis qui la confirme, ou retire cette valeur.",
  },
  bar_chart_value_missing: {
    text: "Au moins un point du graphique ne contient pas de valeur.",
    correction:
      "Ajoute pour chaque point une valeur présente dans une preuve admise.",
  },
  bar_chart_unit_missing: {
    text: "L’unité du graphique est absente.",
    correction: "Indique l’unité utilisée par toutes les valeurs du graphique.",
  },
  bar_chart_value_not_finite: {
    text: "Une valeur du graphique n’est pas un nombre fini exploitable.",
    correction:
      "Remplace-la par une valeur numérique finie explicitement étayée par une preuve admise.",
  },
  bar_chart_evidence_unadmitted: {
    text: "Un point du graphique cite une preuve qui n’est pas admise pour cette révision.",
    correction:
      "Utilise pour chaque point une référence de preuve déjà admise pour le graphique.",
  },
  chart_kind_not_bar: {
    text: "La révision demande un type de graphique autre qu’un graphique à barres.",
    correction: "Régénère un graphique à barres pour cette opération.",
  },
  analytic_question_duplicate: {
    text: "La question analytique du graphique est déjà utilisée par un autre élément.",
    correction:
      "Choisis une question analytique distincte qui correspond aux données de ce graphique.",
  },
  element_order_changed: {
    text: "La proposition a modifié l’ordre des éléments éditoriaux.",
    correction:
      "Conserve l’ordre actuel des éléments et corrige uniquement le contenu demandé.",
  },
  bar_chart_purpose_evidence_missing: {
    text: "Le but du graphique ne cite pas les preuves qui justifient les données affichées.",
    correction:
      "Ajoute au but les identifiants admis des preuves réellement utilisées par les points.",
  },
  bar_chart_purpose_evidence_unadmitted: {
    text: "Le but du graphique cite une preuve qui n’est pas admise.",
    correction:
      "Remplace cette référence par un identifiant admis fourni dans le contexte.",
  },
  chart_purpose_evidence_not_used_by_points: {
    text: "Une preuve citée pour le but du graphique ne justifie aucun de ses points.",
    correction:
      "Ne cite dans le but que les preuves admises effectivement utilisées par les points.",
  },
  editorial_enrichment_chart_render_failed: {
    text: "Le graphique proposé n’a pas pu être rendu localement.",
    correction:
      "Corrige le problème de rendu indiqué par le code du validateur et renvoie un graphique compilable.",
  },
  bar_chart_local_compilation_failed: {
    text: "La compilation locale du graphique a échoué.",
    correction:
      "Simplifie ou corrige la définition du graphique pour qu’elle puisse être compilée localement.",
  },
  bar_chart_media_manifest_missing: {
    text: "Le manifeste des médias du graphique est manquant.",
    correction: "Régénère le graphique avec son manifeste média complet.",
  },
  proposal_workspace_unavailable: {
    text: "L’espace de travail nécessaire à la validation du graphique est indisponible.",
    correction:
      "Recharge l’atelier et demande une nouvelle proposition lorsque la validation est disponible.",
  },
  revision_wire_invalid: {
    text: "La réponse Bridge ne respecte pas le format strict attendu.",
    correction:
      "Renvoie uniquement les blocs demandés dans le format strict prévu.",
  },
  revision_wire_duplicate_block: {
    text: "La réponse Bridge contient plusieurs fois un même bloc.",
    correction: "Ne fournis qu’une seule occurrence de chaque bloc demandé.",
  },
  revision_wire_duplicate_end: {
    text: "La réponse Bridge contient plusieurs marqueurs de fin.",
    correction: "Termine la réponse avec un seul marqueur de fin.",
  },
  revision_wire_data_after_end: {
    text: "La réponse Bridge contient des données après son marqueur de fin.",
    correction: "Place tout le contenu demandé avant l’unique marqueur de fin.",
  },
  revision_wire_marker_invalid: {
    text: "Un marqueur de la réponse Bridge est mal formé ou mal placé.",
    correction:
      "Reprends les marqueurs exacts du format strict demandé et place-les dans l’ordre prévu.",
  },
  revision_wire_unexpected_text: {
    text: "La réponse Bridge contient du texte en dehors des blocs autorisés.",
    correction: "Retire tout texte hors des blocs strictement demandés.",
  },
  revision_wire_refusal_shape_invalid: {
    text: "La réponse mélange un refus Bridge avec d’autres blocs de proposition.",
    correction:
      "Renvoie soit un refus au format attendu, soit les blocs de proposition, sans les mélanger.",
  },
  revision_refusal_code_invalid: {
    text: "Le code fourni pour le refus Bridge n’est pas admis.",
    correction: "Utilise un code de refus autorisé par le format demandé.",
  },
  revision_refusal_reason_missing: {
    text: "Le refus Bridge ne contient pas de motif.",
    correction:
      "Ajoute une raison concise au refus ou fournis une proposition valide.",
  },
  revision_wire_missing_block: {
    text: "La réponse Bridge ne contient pas un bloc obligatoire.",
    correction: "Fournis tous les blocs exigés pour cette opération.",
  },
  revision_wire_shape_invalid: {
    text: "Les blocs de la réponse Bridge ne correspondent pas à la forme attendue.",
    correction:
      "Renvoie les blocs attendus dans leur forme et leur ordre exacts.",
  },
  revision_wire_action_invalid: {
    text: "L’opération indiquée dans la réponse Bridge n’est pas reconnue.",
    correction: "Utilise l’opération explicitement demandée pour cette cible.",
  },
  revision_wire_hash_invalid: {
    text: "Un hash requis dans la réponse Bridge est mal formé.",
    correction:
      "Reprends exactement les empreintes fournies dans le contexte de la proposition.",
  },
  revision_wire_rationale_missing: {
    text: "La proposition Bridge ne contient pas la justification obligatoire.",
    correction:
      "Ajoute une justification concise qui explique la modification proposée.",
  },
  revision_wire_after_invalid: {
    text: "Le bloc AFTER ne contient pas un JSON valide.",
    correction:
      "Renvoie un bloc AFTER avec un JSON valide dans la forme attendue pour cette révision.",
  },
  revision_wire_after_shape_invalid: {
    text: "Le JSON du bloc AFTER ne respecte pas la forme attendue.",
    correction:
      "Reprends exactement le schéma AFTER demandé en conservant les champs hors cible.",
  },
  revision_wire_end_missing: {
    text: "La réponse Bridge ne contient pas le marqueur de fin obligatoire.",
    correction: "Termine la réponse avec le marqueur de fin exact demandé.",
  },
  revision_wire_markup_forbidden: {
    text: "La réponse Bridge contient du balisage interdit.",
    correction:
      "Retire le balisage et renvoie uniquement le format strict demandé.",
  },
  proposal_operation_unsupported: {
    text: "L’opération proposée n’est pas prise en charge pour cette cible.",
    correction: "Choisis une opération proposée pour l’élément sélectionné.",
  },
  enrichment_revision_patch_invalid: {
    text: "Le patch de révision visuelle est invalide.",
    correction:
      "Reprends la forme attendue et ne modifie aucun champ hors de la cible demandée.",
  },
  enrichment_element_not_found: {
    text: "L’élément enrichi visé n’existe plus dans la version courante.",
    correction:
      "Recharge l’atelier et repars de l’élément actuellement sélectionné.",
  },
  enrichment_element_kind_mismatch: {
    text: "Le type de l’élément ne correspond pas à l’opération de révision demandée.",
    correction:
      "Choisis une opération compatible avec le type de l’élément sélectionné.",
  },
  enrichment_target_stale: {
    text: "L’élément enrichi a changé depuis la préparation de la révision.",
    correction:
      "Recharge l’atelier et régénère depuis l’état courant de l’élément.",
  },
  enrichment_placement_changed: {
    text: "L’emplacement de l’élément enrichi a changé.",
    correction:
      "Recharge l’atelier et conserve l’ancre éditoriale actuellement affichée.",
  },
  editorial_anchor_stale: {
    text: "Le paragraphe d’ancrage a changé ou a été supprimé.",
    correction:
      "Actualise l’atelier et choisis un paragraphe d’ancrage encore disponible.",
  },
  enrichment_caption_invalid: {
    text: "La légende est absente, trop longue ou ne respecte pas les règles de l’atelier.",
    correction:
      "Rédige une légende non vide, concise et conforme aux règles de texte brut.",
  },
  enrichment_revision_no_change: {
    text: "La révision proposée ne change pas l’élément visé.",
    correction:
      "Propose une modification réelle et utile de la cible sélectionnée.",
  },
  editorial_caption_text_violation: {
    text: "La légende contient du balisage ou une URL interdite.",
    correction: "Réécris la légende en texte brut, sans balisage ni URL.",
  },
  enrichment_move_anchor_invalid: {
    text: "Le paragraphe choisi pour déplacer l’élément n’est pas valide.",
    correction:
      "Choisis une ancre éditoriale disponible parmi celles proposées par l’atelier.",
  },
  enrichment_order_invalid: {
    text: "L’ordre demandé ne correspond pas aux éléments présents dans ce paragraphe.",
    correction:
      "Utilise chaque élément du groupe dans son ordre actuel ou dans un nouvel ordre complet valide.",
  },
  enrichment_order_group_unsupported: {
    text: "Ce groupe d’éléments ne peut pas être réordonné.",
    correction:
      "Demande une opération prise en charge pour ce groupe d’éléments.",
  },
  enrichment_revision_unsupported_operation: {
    text: "L’opération de révision visuelle demandée n’est pas prise en charge.",
    correction: "Choisis une opération proposée pour cet élément.",
  },
  editorial_figure_not_found: {
    text: "La figure sélectionnée n’existe plus dans le catalogue.",
    correction:
      "Choisis une figure encore présente dans le catalogue de l’atelier.",
  },
  editorial_figure_not_eligible: {
    text: "La figure sélectionnée n’est pas admissible pour cet élément.",
    correction:
      "Choisis une figure admissible du catalogue qui convient à la cible.",
  },
  editorial_figure_not_changed: {
    text: "La figure sélectionnée est déjà utilisée par cet élément.",
    correction:
      "Choisis une autre figure admissible qui n’est pas déjà utilisée.",
  },
  brief_figure_limit_exceeded: {
    text: "La brève a atteint sa limite de trois figures intégrées.",
    correction:
      "Réduis le nombre de figures intégrées avant de proposer ce remplacement.",
  },
  source_figure_inventory_limit_exceeded: {
    text: "L’inventaire de figures a atteint sa limite autorisée.",
    correction:
      "Réduis la sélection de figures pour rester sous la limite de l’inventaire.",
  },
  figure_catalog_unavailable: {
    text: "Le catalogue des figures est temporairement indisponible.",
    correction:
      "Recharge l’atelier et réessaie lorsque le catalogue sera disponible.",
  },
  proposal_base_unavailable: {
    text: "Le texte de référence nécessaire à cette proposition est indisponible.",
    correction:
      "Recharge l’atelier et demande une proposition depuis un bloc de référence disponible.",
  },
  editorial_read_only: {
    text: "La version courante est en lecture seule et ne peut pas être modifiée.",
    correction:
      "Ouvre une version modifiable avant de demander une nouvelle proposition à Bridge.",
  },
  caption_required: {
    text: "La légende obligatoire est absente.",
    correction: "Ajoute une légende courte en texte brut.",
  },
  caption_too_long: {
    text: "La légende dépasse la longueur autorisée.",
    correction:
      "Raccourcis la légende jusqu’à respecter la limite de l’élément.",
  },
  canonical_invariant: {
    text: "La proposition modifie un champ qui doit rester inchangé.",
    correction:
      "Conserve tous les champs hors cible et ne modifie que l’élément demandé.",
  },
  evidence_pack_unavailable: {
    text: "Le paquet de preuves nécessaire à cette révision n’a pas pu être chargé.",
    correction:
      "Recharge l’atelier et régénère la proposition depuis le contexte de preuves disponible.",
  },
  diagram_evidence_unadmitted: {
    text: "Le diagramme cite une preuve qui n’est pas admise pour cette révision.",
    correction:
      "Utilise uniquement les preuves déjà admises pour le diagramme.",
  },
  diagram_evidence_not_previously_admitted: {
    text: "Le diagramme ajoute une preuve qui n’était pas admise dans sa version précédente.",
    correction:
      "Conserve les références déjà admises pour ce diagramme et n’en ajoute aucune.",
  },
  diagram_purpose_unsupported: {
    text: "Le but analytique proposé n’est pas pris en charge pour ce diagramme.",
    correction:
      "Choisis un but analytique pris en charge par le profil du diagramme.",
  },
  diagram_purpose_evidence_changed: {
    text: "Les preuves utilisées par le but analytique ont changé.",
    correction:
      "Conserve les preuves précédemment admises pour le but du diagramme.",
  },
  diagram_purpose_evidence_unadmitted: {
    text: "Le but du diagramme cite une preuve qui n’est pas admise.",
    correction:
      "Remplace cette référence par une preuve admise déjà fournie dans le contexte.",
  },
  diagram_purpose_evidence_not_used_by_graph: {
    text: "Une preuve du but analytique n’est utilisée par aucune relation du diagramme.",
    correction:
      "Ne cite dans le but que les preuves admises effectivement utilisées par le graphe.",
  },
  diagram_text_policy_violation: {
    text: "Un texte du diagramme enfreint la règle éditoriale indiquée par le diagnostic.",
    correction:
      "Réécris le champ signalé en texte brut et fondé sur les preuves admises.",
  },
  diagram_profile_and_caption_required: {
    text: "Le diagramme ne fournit pas son profil et sa légende obligatoires.",
    correction:
      "Ajoute le profil de diagramme demandé et une légende concise en texte brut.",
  },
  bar_chart_text_policy_violation: {
    text: "Un texte du graphique enfreint la règle éditoriale indiquée par le diagnostic.",
    correction:
      "Réécris le champ signalé en texte brut et fondé sur les preuves admises.",
  },
} as const satisfies Record<string, DiagnosticCopy>;

const DIAGNOSTIC_CODE_FIELDS = [
  "code",
  "reason",
  "validator_code",
  "reason_code",
  "diagnostic_code",
] as const;

const BAR_CHART_REFUSAL_REASONS = new Set([
  "bar_chart_no_points",
  "bar_chart_value_missing",
  "bar_chart_value_not_finite",
  "bar_chart_value_not_evidenced",
  "bar_chart_unit_missing",
  "bar_chart_dropped_by_validation",
]);

const BAR_CHART_REGENERATION_CORRECTION =
  "Régénère le graphique en donnant une valeur chiffrée et l’unité pour chaque point, chacune appuyée par un identifiant de preuve admis, sinon propose plutôt un tableau.";

function codeStrings(value: unknown): string[] {
  if (typeof value === "string" && value.trim()) return [value.trim()];
  if (Array.isArray(value)) {
    return value
      .filter(
        (item): item is string =>
          typeof item === "string" && item.trim().length > 0,
      )
      .map((item) => item.trim());
  }
  return [];
}

/** Returns every string code field for the technical disclosure in the card. */
export function proposalDiagnosticCodes(
  diagnostics: Record<string, unknown>,
): string[] {
  const codes = DIAGNOSTIC_CODE_FIELDS.flatMap((field) =>
    codeStrings(diagnostics[field]),
  );
  codes.push(...codeStrings(diagnostics.rejections));
  return [...new Set(codes)];
}

/** Returns validated unsupported values carried by a text refusal diagnostic. */
export function unsupportedLiteralDiagnosticValues(
  diagnostics: Record<string, unknown>,
): string[] {
  if (
    !proposalDiagnosticCodes(diagnostics).includes(
      "manual_edit_new_fact_unadmitted",
    )
  ) {
    return [];
  }
  return [
    ...new Set(
      parseEditorialUnsupportedLiterals(diagnostics.unsupported_literals).map(
        (literal) => literal.value,
      ),
    ),
  ];
}

function diagnosticContext(diagnostics: Record<string, unknown>): string {
  const context: string[] = [];
  const field = shortDiagnosticValue(diagnostics.field);
  const pointIndex = diagnostics.point_index;
  const elementKey = shortDiagnosticValue(diagnostics.element_key);
  const itemKind = shortDiagnosticValue(diagnostics.item_kind);

  if (field) context.push(`champ ${field}`);
  if (typeof pointIndex === "number" && Number.isInteger(pointIndex)) {
    context.push(`point ${pointIndex}`);
  }
  if (itemKind) context.push(`type d’élément ${itemKind}`);
  if (elementKey) context.push(`clé d’élément ${elementKey}`);
  return context.length > 0 ? ` Contexte : ${context.join(" ; ")}.` : "";
}

function shortDiagnosticValue(value: unknown): string | null {
  if (typeof value !== "string") return null;
  const normalized = value
    .trim()
    .replace(/[\r\n]+/g, " ")
    .slice(0, 80);
  return normalized || null;
}

function diagnosticStrings(value: unknown): string[] {
  if (!Array.isArray(value)) return [];
  return value
    .filter(
      (item): item is string =>
        typeof item === "string" && item.trim().length > 0,
    )
    .map((item) => item.trim());
}

function barChartPointIndexes(diagnostics: Record<string, unknown>): number[] {
  return Array.isArray(diagnostics.point_indexes)
    ? [
        ...new Set(
          diagnostics.point_indexes.filter(
            (index): index is number =>
              typeof index === "number" &&
              Number.isSafeInteger(index) &&
              index >= 0,
          ),
        ),
      ]
    : [];
}

function formatBarChartPointIndexes(indexes: number[]): string {
  const displayed = indexes.slice(0, 3).map((index) => String(index + 1));
  if (displayed.length === 1) return displayed[0] ?? "";
  if (displayed.length === 2) {
    return `${displayed[0]} et ${displayed[1]}`;
  }
  if (displayed.length === 3) {
    if (indexes.length <= 3) {
      return `${displayed[0]}, ${displayed[1]} et ${displayed[2]}`;
    }
    const remaining = indexes.length - 3;
    return `${displayed.join(", ")} et ${remaining} autre${remaining > 1 ? "s" : ""}`;
  }
  return "";
}

function sentenceClause(sentence: string): string {
  return sentence
    .replace(/[.!?]$/, "")
    .replace(/^./, (character) => character.toLowerCase());
}

function barChartDiagnosticText(
  code: string,
  diagnostics: Record<string, unknown>,
): string | null {
  const indexes = barChartPointIndexes(diagnostics);
  const pointList = formatBarChartPointIndexes(indexes);
  const missing = diagnosticStrings(diagnostics.missing);

  switch (code) {
    case "bar_chart_no_points":
      return "Le graphique ne contient aucun point.";
    case "bar_chart_value_missing":
      if (!pointList) return null;
      return indexes.length === 1
        ? `Le point ${pointList} du graphique n’a pas de valeur.`
        : `Les points ${pointList} du graphique n’ont pas de valeur.`;
    case "bar_chart_value_not_evidenced":
      if (!pointList) return null;
      return indexes.length === 1
        ? `La valeur du point ${pointList} n’est pas étayée par une preuve admise.`
        : `Les valeurs des points ${pointList} ne sont pas étayées par une preuve admise.`;
    case "bar_chart_value_not_finite":
      if (!pointList) return null;
      return indexes.length === 1
        ? `La valeur du point ${pointList} n’est pas un nombre fini exploitable.`
        : `Les valeurs des points ${pointList} ne sont pas des nombres finis exploitables.`;
    case "bar_chart_unit_missing":
      return missing.includes("unit")
        ? "Aucune unité n’est indiquée pour le graphique."
        : null;
    case "bar_chart_dropped_by_validation": {
      const details = diagnosticStrings(diagnostics.rejections)
        .filter(
          (rejection) =>
            rejection !== "bar_chart_dropped_by_validation" &&
            rejection !== "bar_chart_insufficient_data",
        )
        .map((rejection) => {
          const text =
            barChartDiagnosticText(rejection, diagnostics) ??
            DIAGNOSTIC_COPY[rejection as keyof typeof DIAGNOSTIC_COPY]?.text;
          return text
            ? sentenceClause(text)
            : "un motif de validation non reconnu";
        });

      for (const missingField of missing) {
        const missingCode =
          missingField === "value"
            ? "bar_chart_value_missing"
            : missingField === "unit"
              ? "bar_chart_unit_missing"
              : missingField === "evidence"
                ? "bar_chart_value_not_evidenced"
                : null;
        if (!missingCode) continue;
        const text =
          barChartDiagnosticText(missingCode, diagnostics) ??
          DIAGNOSTIC_COPY[missingCode].text;
        details.push(sentenceClause(text));
      }

      const uniqueDetails = [...new Set(details)];
      return uniqueDetails.length > 0
        ? `Le graphique a été retiré par la validation (${uniqueDetails.join(" ; ")}).`
        : "Le graphique a été retiré par la validation.";
    }
    default:
      return null;
  }
}

/**
 * Turns the persisted diagnostic code fields into operator-facing French.
 * Unknown and malformed codes stay visible through proposalDiagnosticCodes,
 * while the headline retains the established generic refusal sentence.
 */
export function explainProposalDiagnostics(
  diagnostics: Record<string, unknown>,
  operation?: EditorialProposalOperation,
): EditorialProposalDiagnosticExplanation {
  const codes = proposalDiagnosticCodes(diagnostics);
  const uniqueCodes = [...new Set(codes)];
  const reason =
    shortDiagnosticValue(diagnostics.reason) ??
    shortDiagnosticValue(diagnostics.reason_code);
  const hasStructuredBarChartRefusal =
    diagnostics.code === "bar_chart_insufficient_data" &&
    ["reason", "point_indexes", "missing"].some((field) =>
      Object.prototype.hasOwnProperty.call(diagnostics, field),
    ) &&
    reason !== null &&
    BAR_CHART_REFUSAL_REASONS.has(reason);
  const isDroppedBarChartRefusal =
    hasStructuredBarChartRefusal &&
    reason === "bar_chart_dropped_by_validation";
  const rejectedCodes = diagnosticStrings(diagnostics.rejections);
  const problemCodes = uniqueCodes.filter(
    (code) =>
      !(
        hasStructuredBarChartRefusal && code === "bar_chart_insufficient_data"
      ) &&
      !(
        isDroppedBarChartRefusal &&
        code !== reason &&
        rejectedCodes.includes(code)
      ),
  );
  const specificCodes = problemCodes.filter(
    (code) =>
      code !== "revision_not_applicable" &&
      Object.prototype.hasOwnProperty.call(DIAGNOSTIC_COPY, code),
  );
  const consideredCodes =
    specificCodes.length > 0
      ? problemCodes.filter((code) => code !== "revision_not_applicable")
      : problemCodes;
  const context = diagnosticContext(diagnostics);
  const problems: EditorialProposalDiagnosticProblem[] = [];
  const textRewrite =
    operation === "rewrite_title" ||
    operation === "rewrite_lead" ||
    operation === "rewrite_paragraph" ||
    operation === "rewrite_section" ||
    operation === "rename_section";

  for (const code of consideredCodes) {
    const copy = DIAGNOSTIC_COPY[code as keyof typeof DIAGNOSTIC_COPY];
    if (!copy) continue;
    const textRewriteCopy =
      code === "manual_edit_new_fact_unadmitted" && textRewrite
        ? {
            text: "Une valeur technique de la proposition n’est pas étayée par les preuves admises.",
            correction:
              "Retire cette valeur ou appuie-la explicitement sur une preuve admise.",
          }
        : copy;
    const chartText = barChartDiagnosticText(code, diagnostics);
    problems.push({
      code,
      text: chartText ?? `${textRewriteCopy.text}${context}`,
      correction: hasStructuredBarChartRefusal
        ? BAR_CHART_REGENERATION_CORRECTION
        : textRewriteCopy.correction,
    });
  }

  const regenerationMessage =
    problems.length > 0
      ? [
          "Ta proposition précédente a rencontré ces problèmes :",
          ...problems.map(
            (problem) =>
              `- ${problem.text} Correction demandée : ${problem.correction}`,
          ),
          "Régénère la proposition en corrigeant ces points, sans ajouter de fait non étayé, en n’utilisant que les identifiants de preuve fournis.",
        ].join("\n")
      : null;

  return {
    headline:
      problems.length > 0
        ? "La proposition doit être corrigée avant son utilisation."
        : EDITORIAL_REFUSAL_MESSAGES.revision_not_applicable,
    problems,
    regenerationMessage,
  };
}
