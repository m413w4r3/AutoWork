import { InvestigationApiError } from "../../../api/investigation";
import type { CitationViolationPayload } from "../../../api/investigation";
import { WorkshopApiError } from "../api/client";

export interface DescribedApiError {
  code: string;
  status: number;
  message: string;
}

const MESSAGES: Record<string, string> = {
  network_error:
    "Bridge ou l’API est indisponible ; aucune écriture n’a été effectuée.",
  bridge_checkpoint_pending:
    "Un point de contrôle Bridge est en attente ; réessayez après sa résolution.",
  ambiguous_tool_invocation_requires_reconciliation:
    "Une demande Bridge précédente reste incertaine. Pour éviter un nouvel envoi en doublon, réconciliez d’abord cette invocation.",
  stale_invocation_version:
    "L’invocation a changé depuis son affichage. Rechargez l’enquête avant de décider.",
  invocation_reconciliation_conflict:
    "Une décision différente existe déjà pour cette invocation. Rechargez l’enquête.",
  invocation_reconciliation_not_required:
    "Cette invocation n’exige plus de réconciliation. Rechargez l’enquête.",
  invocation_audit_unavailable:
    "La décision humaine n’a pas pu être enregistrée car l’audit est indisponible.",
  bridge_response_pending:
    "Bridge n’a pas encore renvoyé de réponse exploitable ; la proposition reste en attente.",
  bridge_response_unusable:
    "La réponse Bridge est inutilisable : aucune observation de réponse ne peut fonder une note.",
  note_revision_source_invalid:
    "La proposition source n’a pas de texte Bridge vérifié pour cette révision.",
  note_revision_text_too_long:
    "Le texte de la proposition dépasse la limite de 20 000 caractères pour une révision.",
  note_revision_reference_unresolved:
    "La correction n’a pas pu être préparée : une référence de la proposition source reste invérifiable dans le nouveau dossier. Demandez une nouvelle proposition Bridge.",
  bridge_provenance_invalid:
    "La provenance Bridge de cette proposition est invalide.",
  bridge_authorship_required:
    "Le serveur exige une provenance Bridge pour ce texte ; la saisie libre est refusée.",
  bridge_prose_forbidden:
    "La prose non issue de Bridge est refusée sur cette enquête.",
  bridge_modified_prose_forbidden:
    "La prose Bridge modifiée ne peut pas être acceptée.",
  external_disclosure_denied:
    "La divulgation externe est refusée par l’enveloppe G2.",
  g2_context_budget_exhausted:
    "Le budget G2 approuvé ne couvre pas cette demande Bridge ; aucune transmission n’a été effectuée.",
  operator_mode_required:
    "L’enquête n’est pas en mode opérateur ; la consultation Bridge est impossible.",
  investigation_not_started:
    "L’enquête n’a pas encore démarré ; la demande Bridge est impossible.",
  stale_working_state:
    "L’état de travail a changé depuis l’affichage ; rechargez avant de redemander.",
  stale_note_proposal:
    "Proposition périmée : l’avis a changé depuis la demande. Rechargement des données…",
  stale_version:
    "Version périmée : une version plus récente existe. Rechargement des données…",
  stale_base:
    "La base de publication a changé depuis la proposition. Rechargez les ancres et la proposition.",
  version_hash_mismatch:
    "La version et le hash ne correspondent pas à la proposition affichée.",
  invalid_note_anchor:
    "Ancre invalide ou absente de la base de publication (lead:NNNN ou section:I:paragraph:NNNN). Rechargez les ancres.",
  invalid_observation_anchor:
    "Ancre absente de la base de publication épinglée de l’avis. Rechargez les ancres avant de redemander.",
  note_anchor_text_changed:
    "Le texte du paragraphe ciblé a changé depuis la proposition. Rechargez les ancres et la proposition.",
  note_block_ref_stale:
    "Un élément d’article référencé a changé (hash ou ancre). Rechargez les ancres et la proposition.",
  note_code_ref_stale:
    "Une référence de code ne correspond plus aux octets de l’observation. Rechargez la proposition.",
  excerpt_not_safe_text:
    "L’extrait contient des octets non imprimables ; affichez-le en hexadécimal.",
  excerpt_range_out_of_bounds:
    "La plage demandée dépasse les octets disponibles dans l’observation.",
  note_chart_without_evidence:
    "Un graphique référencé ne porte pas de preuve. Rechargez la proposition et faites-la réviser.",
  note_figure_source_missing:
    "Une figure référencée n’a pas de source connue dans le document. Rechargez la proposition.",
  note_ioc_ref_unresolved:
    "Une référence IOC ne résout aucune observation de cette enquête. Rechargez la proposition.",
  invalid_note_content_block:
    "Un bloc de contenu est invalide ou d’un type inconnu. Rechargez la proposition ou retirez la référence.",
  invalid_note_target: "Le type de bloc cible ne correspond pas à l’ancre.",
  invalid_note_citation:
    "Une référence citée est invalide ou n’appartient pas à cette enquête.",
  advisory_observation_not_evidence:
    "Une observation consultative ne peut jamais être citée comme preuve.",
  citations_invalid:
    "Les références de la note n’ont pas passé la vérification canonique. Vérifiez les findings et observations cités, choisissez la nature observation si aucun finding supporté n’existe, puis retirez toute observation consultative.",
  invalid_note_proposal_status:
    "Le statut de la proposition ne permet pas cette action.",
  invalid_opinion_state: "L’état de l’avis ne permet pas cette action.",
  note_proposal_not_found: "La proposition n’existe plus pour cette enquête.",
  opinion_not_found: "Aucun avis n’existe encore pour cette enquête.",
  bridge_drafting_ack_required:
    "La couverture de rédaction Bridge doit être reconnue avant l’approbation.",
  idempotency_conflict:
    "Conflit d’idempotence : la demande a déjà été enregistrée avec un autre contenu.",
  idempotency_key_invalid: "Clé d’idempotence invalide.",
  idempotency_scope_invalid: "Portée d’idempotence invalide.",
  operator_payload_invalid_or_sensitive:
    "Le contenu de la demande est refusé (données sensibles ou invalides).",
  requester_actor_id_required: "Identité d’auteur requise par le serveur.",
  invocation_attribution_invalid: "L’attribution de l’invocation est invalide.",
  investigation_not_found: "Enquête introuvable.",
  investigation_api_error:
    "L’API a refusé la requête sans code métier exploitable.",
  verified_human_operator_required:
    "Une identité humaine vérifiée est requise pour cette action.",
};

function recordOf(value: unknown): Record<string, unknown> | null {
  return typeof value === "object" && value !== null && !Array.isArray(value)
    ? (value as Record<string, unknown>)
    : null;
}

export interface AmbiguousInvocationRecovery {
  invocationId: string;
  expectedVersion: number;
}

export function ambiguousInvocationRecovery(
  error: unknown,
): AmbiguousInvocationRecovery | null {
  if (
    !(
      error instanceof WorkshopApiError ||
      error instanceof InvestigationApiError
    ) ||
    error.code !== "ambiguous_tool_invocation_requires_reconciliation"
  ) {
    return null;
  }
  const outer = recordOf(error.details);
  const details = recordOf(outer?.["details"]) ?? outer;
  if (details?.["invocation_status"] !== "needs_review") return null;
  const humanAction = recordOf(details["human_reconciliation"]);
  const fallbackAction = recordOf(details["next_action"]);
  const invocationId = details["existing_invocation_id"];
  const expectedVersion =
    humanAction?.["expected_version"] ?? fallbackAction?.["expected_version"];
  if (
    typeof invocationId !== "string" ||
    !/^[0-9a-f]{8}-[0-9a-f]{4}-[1-8][0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$/i.test(
      invocationId,
    ) ||
    typeof expectedVersion !== "number" ||
    !Number.isInteger(expectedVersion) ||
    expectedVersion < 1
  ) {
    return null;
  }
  return { invocationId, expectedVersion };
}

function failedCitationAliases(error: unknown): string[] {
  let details: Record<string, unknown> | null = null;
  if (error instanceof WorkshopApiError) {
    details = error.details;
  } else if (error instanceof InvestigationApiError) {
    const outer = recordOf(error.details);
    details = recordOf(outer?.["details"]);
  }
  const aliases = details?.["failed_citations"];
  if (!Array.isArray(aliases)) return [];
  return [...new Set(aliases)].filter(
    (alias): alias is string =>
      typeof alias === "string" && /^\[E[1-9][0-9]*\]$/.test(alias),
  );
}

function citationDetails(error: unknown): {
  violations: CitationViolationPayload[];
  references: string[];
} {
  let details: Record<string, unknown> | null = null;
  if (error instanceof WorkshopApiError) {
    details = error.details;
  } else if (error instanceof InvestigationApiError) {
    const outer = recordOf(error.details);
    details = recordOf(outer?.["details"]);
  }
  const rawViolations = details?.["citation_violations"];
  const violations = Array.isArray(rawViolations)
    ? rawViolations.flatMap((item): CitationViolationPayload[] => {
        const record = recordOf(item);
        if (
          record === null ||
          typeof record["code"] !== "string" ||
          typeof record["block_type"] !== "string" ||
          !(
            typeof record["reference_id"] === "string" ||
            record["reference_id"] === null
          ) ||
          typeof record["message"] !== "string"
        ) {
          return [];
        }
        return [
          {
            code: record["code"],
            block_type: record["block_type"],
            reference_id: record["reference_id"],
            message: record["message"],
          },
        ];
      })
    : [];
  const rawReferences = details?.["cited_references"];
  const references = Array.isArray(rawReferences)
    ? [...new Set(rawReferences)].filter(
        (reference): reference is string => typeof reference === "string",
      )
    : [];
  return { violations, references };
}

const CITATION_VIOLATION_MESSAGES: Record<string, string> = {
  finding_not_found: "Un finding cité n’existe pas dans cette enquête.",
  observation_not_found:
    "Une observation citée n’existe pas dans cette enquête.",
  advisory_observation_not_evidence:
    "Une observation consultative ne peut pas servir de preuve.",
  fact_without_supported_finding:
    "Un fait doit s’appuyer sur un finding supporté et ses observations canoniques ; ajoutez un finding supporté ou qualifiez la note en observation.",
  supported_finding_without_observation:
    "Un finding supporté doit citer au moins une observation canonique existante ; corrigez ses références d’observation.",
  analyst_observation_not_supported:
    "Une note déclarée observée doit citer une observation canonique ou un finding supporté.",
};

const CITATION_BLOCK_LABELS: Record<string, string> = {
  key_findings: "Apports de l’enquête",
  additional_samples: "Échantillons complémentaires",
  infection_chain_and_capabilities: "Chaîne d’infection et capacités",
  network_and_infrastructure: "Activité réseau et infrastructure",
  claim_verification: "Vérification des affirmations",
  proposed_detections: "Détections proposées",
  uncertainties_and_next_leads: "Incertitudes et prochaines pistes",
  analyst_observations: "Observations de l’analyste",
  implant_materials: "Matériaux d’implant",
};

export function describeCitationViolation(
  violation: CitationViolationPayload,
): string {
  const explanation =
    CITATION_VIOLATION_MESSAGES[violation.code] ??
    "Une référence de la note n’est pas vérifiable.";
  const reference =
    violation.reference_id === null
      ? ""
      : ` Référence concernée : ${violation.reference_id}.`;
  const block =
    CITATION_BLOCK_LABELS[violation.block_type] ?? violation.block_type;
  return `Bloc « ${block} » : ${explanation}${reference}`;
}

function localizedMessage(
  code: string,
  error: unknown,
  fallback: string,
): string {
  if (code !== "citations_invalid") return fallback;
  const aliases = failedCitationAliases(error);
  const { violations, references } = citationDetails(error);
  const messages = violations.map(describeCitationViolation);
  if (messages.length === 0) {
    messages.push(MESSAGES.citations_invalid ?? fallback);
  }
  if (references.length > 0) {
    messages.push(`Références citées : ${references.join(", ")}.`);
  }
  if (aliases.length > 0) {
    messages.push(`Alias inline concernés : ${aliases.join(", ")}.`);
  }
  return `Acceptation refusée : ${messages.join(" ")}`;
}

export function describeApiError(error: unknown): DescribedApiError {
  if (error instanceof WorkshopApiError) {
    return {
      code: error.code,
      status: error.status,
      message: localizedMessage(
        error.code,
        error,
        MESSAGES[error.code] ?? error.message,
      ),
    };
  }
  if (error instanceof InvestigationApiError) {
    return {
      code: error.code,
      status: error.status,
      message: localizedMessage(
        error.code,
        error,
        MESSAGES[error.code] ?? error.message,
      ),
    };
  }
  return {
    code: "network_error",
    status: 0,
    message: MESSAGES.network_error ?? "Erreur inconnue.",
  };
}

/** Translate a typed server code already known to the note contracts. */
export function describeErrorCode(code: string): string {
  return MESSAGES[code] ?? code;
}

export function isStaleProposalError(error: unknown): boolean {
  const described = describeApiError(error);
  return (
    described.code === "stale_note_proposal" ||
    described.code === "stale_version" ||
    described.code === "stale_base" ||
    described.code === "version_hash_mismatch"
  );
}

export function isBridgeAcknowledgementError(error: unknown): boolean {
  return describeApiError(error).code === "bridge_drafting_ack_required";
}

/**
 * Refusals that invalidate the displayed anchor space or its pinned base: the
 * picker must be reloaded before another drafting request.
 */
const ANCHOR_RELOAD_CODES = new Set<string>([
  "invalid_note_anchor",
  "invalid_observation_anchor",
  "note_anchor_text_changed",
  "note_block_ref_stale",
  "note_code_ref_stale",
  "stale_base",
]);

export function isAnchorReloadError(error: unknown): boolean {
  return ANCHOR_RELOAD_CODES.has(describeApiError(error).code);
}

/**
 * The ingest route may answer 202 with a `detail.code` body when Bridge has
 * not produced a persisted answer yet; 202 is a transport success, so the
 * view has to read that body instead of trusting the declared shape.
 */
export function pendingIngestCode(value: unknown): DescribedApiError | null {
  const record = recordOf(value);
  const detail = recordOf(record?.detail);
  const code = detail?.code;
  if (typeof code !== "string") return null;
  const message = detail?.message;
  return {
    code,
    status: 202,
    message:
      MESSAGES[code] ??
      (typeof message === "string" && message.length > 0
        ? message
        : "Bridge n’a pas encore renvoyé de réponse exploitable."),
  };
}
