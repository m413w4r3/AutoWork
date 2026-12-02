import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";

import {
  createIdempotencyKey,
  investigationRequest,
  investigationQueryKeys,
  type CitationViolationPayload,
  type InvestigationOpinionBlock,
  type OpinionBlockType,
  type OpinionQualification,
  type ProtocolDiagramKind,
} from "./investigation";

export interface OpinionProvenance {
  investigation_id: string;
  synthesis_artifact_id: string;
  synthesis_sha256: string;
  base_publication_artifact_id: string;
  base_publication_sha256: string;
}

export interface AnalystOpinionVersion {
  schema: "analyst-opinion.v1";
  id: string;
  version: number;
  investigation_id: string;
  synthesis_artifact_id: string;
  synthesis_sha256: string;
  base_publication_artifact_id: string;
  base_publication_sha256: string;
  blocks: InvestigationOpinionBlock[];
  protocol_figures?: OpinionProtocolFigure[];
  operator_figures?: OpinionOperatorFigure[];
  unresolved_points: string[];
  author_id: string;
  reviewer_id: string | null;
  status: "draft" | "approved" | "rejected";
  created_at: string;
  content_sha256: string;
  renderable_blocks: InvestigationOpinionBlock[];
  implant_materials: ImplantMaterialEdit[];
  implant_materials_section: ImplantMaterialsSection | null;
  provenance: OpinionProvenance;
  editorial_review?: OpinionEditorialReview;
}

export interface OpinionBridgeDraftingSummary {
  status: "complete" | "partial" | "incomplete";
  section_count: number;
  bridge_authored_section_count: number;
  unlinked_sections: string[];
  requires_acknowledgement: boolean;
  acknowledged: boolean;
  resume_available: boolean;
  diagnosis: string | null;
}

export interface OpinionEditorialReview {
  status: "clear" | "warning" | "blocked";
  bridge_drafting: OpinionBridgeDraftingSummary;
  publication_text_markers: string[];
  missing_annex_references: string[];
  warnings: string[];
}

export type AnalystOpinionErrorCode = "bridge_drafting_ack_required";
export const BRIDGE_DRAFTING_ACK_REQUIRED: AnalystOpinionErrorCode =
  "bridge_drafting_ack_required";

export interface BridgeDraftReference {
  invocation_id: string;
  text_sha256: string;
}

export interface BridgeReviewReference {
  invocation_id: string;
  output_sha256: string;
  reviewed_text_sha256: string;
}

export interface ImplantMaterialsSection {
  type: "implant_materials";
  text: string;
  bridge_authored: boolean;
  bridge_draft_ref: BridgeDraftReference | null;
  bridge_review_ref: BridgeReviewReference | null;
}

export interface ImplantMaterialEdit {
  type:
    | "rc4_key"
    | "aes_key"
    | "passphrase"
    | "xor_scheme"
    | "attacker_github_c2_token"
    | "other";
  value: string;
  role: string;
  sample_location: string;
  sample_sha256: string;
  evidence_observation_id: string;
}

export interface OpinionProtocolFigure {
  kind: ProtocolDiagramKind;
  model_sha256: string;
  spec_sha256: string;
  asset_id: string;
  asset_sha256: string;
  preview_sha256: string;
  pin_sha256: string;
  compiler_name: string;
  compiler_version: string;
  compiler_policy_version: string;
  caption: string;
}

export interface OpinionOperatorFigure {
  screenshot_id: string;
  asset_id: string;
  path: string;
  sha256: string;
  mime_type: "image/png" | "image/jpeg" | "image/webp";
  byte_size: number;
  caption: string;
  author_id: string;
  uploaded_at: string;
  provenance: "screenshot fourni par l’opérateur";
  probative: false;
}

export interface AnalystOpinionResponse {
  draft: AnalystOpinionVersion | null;
  history: AnalystOpinionVersion[];
  citation_violations: CitationViolationPayload[];
  renderable_blocks: InvestigationOpinionBlock[];
  provenance: OpinionProvenance | null;
}

export interface OpinionCompositionSelection {
  finding_ids?: string[];
  claim_ids?: string[];
  block_types?: OpinionBlockType[];
}

export interface OpinionCompositionInput {
  selection?: OpinionCompositionSelection;
}

export interface OpinionBlockEdit {
  block_type: OpinionBlockType | "implant_materials";
  text: string;
  finding_refs: string[];
  evidence_refs: string[];
  qualification: OpinionQualification;
  certainty: number;
  bridge_authored?: boolean;
  bridge_draft_ref?: BridgeDraftReference | null;
  bridge_review_ref?: BridgeReviewReference | null;
}

export interface ReviseOpinionInput {
  expected_version: number;
  blocks: OpinionBlockEdit[];
  unresolved_points: string[];
  implant_materials?: ImplantMaterialEdit[];
  protocol_model_blob_id?: string;
  protocol_views?: ProtocolDiagramKind[];
  operator_figures?: { screenshot_id: string; caption: string }[];
}

export interface ReviewOpinionInput {
  version: number;
  expected_sha256: string;
  reason: string;
  bridge_drafting_gap_acknowledged?: boolean;
}

export interface PublishOpinionInput {
  version: number;
  expected_base_publication_sha256: string;
  bridge_drafting_gap_acknowledged?: boolean;
}

export interface OpinionDraftMutationResponse {
  draft: AnalystOpinionVersion;
}

export interface HumanNoteEditInput {
  expected_version: number;
  text: string;
  reason: string;
}

export interface HumanNoteEditResponse {
  draft: Pick<
    AnalystOpinionVersion,
    "id" | "version" | "status" | "content_sha256"
  >;
}

export interface RebaseCurrentPublicationResponse {
  draft: Pick<
    AnalystOpinionVersion,
    "id" | "version" | "status" | "content_sha256"
  >;
  rebase: {
    corrected_anchor: null;
    analyst_observation_ids_requiring_review: string[];
    human_review_required: true;
  };
}

export interface ApproveOpinionResponse {
  approved: AnalystOpinionVersion;
  reviewed_version: number;
  approved_version: number;
}

export interface RequestOpinionChangesResponse {
  opinion: AnalystOpinionVersion;
  changes_requested: true;
}

export interface PublishOpinionResponse {
  publication: {
    artifact_id: string;
    run_id: string;
    subject_id: string;
    version: number;
    sha256: string;
    previous_publication_artifact_id: string | null;
  };
  composition_repin_required: true;
  message: string;
}

function postJson<T>(url: string, payload: unknown): Promise<T> {
  return investigationRequest<T>(url, {
    method: "POST",
    headers: {
      "Content-Type": "application/json",
      "Idempotency-Key": createIdempotencyKey(),
    },
    body: JSON.stringify(payload),
  });
}

export const analystOpinionQueryKeys = {
  detail: (investigationId: string) =>
    ["investigation-opinion", investigationId] as const,
};

export function getAnalystOpinion(
  investigationId: string,
): Promise<AnalystOpinionResponse> {
  return investigationRequest(
    `/api/investigations/${encodeURIComponent(investigationId)}/opinion`,
  );
}

export function analystOpinionPreviewPdfUrl(
  opinion: Pick<AnalystOpinionVersion, "id" | "version" | "content_sha256">,
  basePublicationSha256: string,
): string {
  const query = new URLSearchParams({
    version: String(opinion.version),
    opinion_sha256: opinion.content_sha256,
    base_publication_sha256: basePublicationSha256,
  });
  return `/api/opinions/${encodeURIComponent(opinion.id)}/preview.pdf?${query.toString()}`;
}

export interface AnalystOpinionPreviewWarning {
  code: string;
  message: string;
}

export interface AnalystOpinionPreviewPdf {
  blob: Blob;
  opinionId: string;
  opinionVersion: number;
  opinionSha256: string;
  basePublicationSha256: string;
  warnings: AnalystOpinionPreviewWarning[];
}

export class AnalystOpinionPreviewError extends Error {
  constructor(
    message: string,
    public readonly code: string | null = null,
    public readonly status: number | null = null,
  ) {
    super(message);
    this.name = "AnalystOpinionPreviewError";
  }
}

function isRecord(value: unknown): value is Record<string, unknown> {
  return typeof value === "object" && value !== null && !Array.isArray(value);
}

async function previewResponseError(
  response: Response,
): Promise<AnalystOpinionPreviewError> {
  const body: unknown = await response.json().catch(() => null);
  const detail = isRecord(body) ? body.detail : undefined;
  const code =
    isRecord(detail) && typeof detail.code === "string" ? detail.code : null;
  const message =
    typeof detail === "string"
      ? detail
      : isRecord(detail) && typeof detail.message === "string"
        ? detail.message
        : `Le serveur n’a pas pu préparer le PDF (HTTP ${response.status}).`;
  return new AnalystOpinionPreviewError(message, code, response.status);
}

const PREVIEW_FAILURE_MESSAGES: Record<string, string> = {
  typst_compiler_unavailable:
    "Le compilateur Typst n’est pas disponible sur le serveur.",
  typst_compiler_version_mismatch:
    "La version du compilateur Typst ne correspond pas à celle attendue par AutoWork.",
  typst_compilation_error: "La compilation Typst de l’aperçu a échoué.",
  publication_render_template_invalid:
    "Le modèle Typst de publication est invalide ou incomplet.",
  publication_render_document_invalid:
    "Le document de l’avis ne peut pas être rendu en PDF.",
  publication_render_artifact_missing:
    "Une donnée de publication nécessaire à l’aperçu est absente.",
  publication_render_artifact_invalid:
    "Une donnée de publication nécessaire à l’aperçu est invalide.",
  publication_render_media_missing: "Un média référencé par l’avis est absent.",
  publication_render_media_kind_mismatch:
    "Un média référencé par l’avis n’a pas le type attendu.",
  publication_render_media_integrity_mismatch:
    "Un média référencé par l’avis ne correspond pas à son empreinte.",
  publication_render_failed: "Le rendu de la publication a échoué.",
  publication_render_error: "Le rendu de la publication a échoué.",
  opinion_preview_render_failed:
    "Le serveur n’a pas pu produire l’aperçu PDF (échec de rendu).",
  opinion_preview_rendering_unavailable:
    "Le service d’aperçu PDF n’est pas configuré sur le serveur.",
  opinion_preview_failed:
    "L’aperçu PDF a échoué à cause d’une erreur interne du serveur.",
};

export function describeAnalystOpinionPreviewError(error: unknown): string {
  if (!(error instanceof AnalystOpinionPreviewError)) {
    return "L’aperçu PDF n’a pas pu être chargé.";
  }
  const serverMessage = error.message.trim();
  const hasSpecificServerMessage =
    serverMessage !== "" &&
    serverMessage !== error.code &&
    !serverMessage.startsWith("Le serveur n’a pas pu préparer le PDF (HTTP");
  if (hasSpecificServerMessage) {
    return error.code === null
      ? serverMessage
      : `${serverMessage} (code : ${error.code})`;
  }
  const known =
    error.code === null ? undefined : PREVIEW_FAILURE_MESSAGES[error.code];
  if (known !== undefined) {
    return `${known} (code : ${error.code})`;
  }
  if (error.code !== null) {
    return `${serverMessage} (code : ${error.code})`;
  }
  if (error.status !== null && error.status >= 500) {
    return `${serverMessage} (HTTP ${error.status})`;
  }
  return serverMessage;
}

function readAnalystOpinionPreviewWarnings(
  headers: Pick<Headers, "get">,
): AnalystOpinionPreviewWarning[] {
  const raw = headers.get("x-opinion-preview-warnings");
  if (raw === null || raw === "") return [];
  let parsed: unknown;
  try {
    parsed = JSON.parse(raw);
  } catch {
    return [];
  }
  if (!Array.isArray(parsed)) return [];
  return parsed.flatMap((item) => {
    if (
      !isRecord(item) ||
      typeof item.code !== "string" ||
      typeof item.message !== "string"
    ) {
      return [];
    }
    return [{ code: item.code, message: item.message }];
  });
}

function readPdfSignature(blob: Blob): Promise<string> {
  return new Promise((resolve, reject) => {
    const reader = new FileReader();
    reader.onerror = () =>
      reject(reader.error ?? new Error("Impossible de lire le début du PDF."));
    reader.onload = () => {
      if (reader.result instanceof ArrayBuffer) {
        resolve(new TextDecoder().decode(reader.result));
      } else {
        reject(new Error("Impossible de lire le début du PDF."));
      }
    };
    reader.readAsArrayBuffer(blob.slice(0, 5));
  });
}

export async function fetchAnalystOpinionPreviewPdf(
  opinion: Pick<AnalystOpinionVersion, "id" | "version" | "content_sha256">,
  basePublicationSha256: string,
  signal: AbortSignal,
): Promise<AnalystOpinionPreviewPdf> {
  const response = await fetch(
    analystOpinionPreviewPdfUrl(opinion, basePublicationSha256),
    { signal },
  );
  if (!response.ok) throw await previewResponseError(response);

  const contentType = response.headers
    .get("content-type")
    ?.split(";", 1)[0]
    ?.trim()
    .toLowerCase();
  if (contentType !== "application/pdf") {
    throw new AnalystOpinionPreviewError(
      "La réponse reçue n’est pas un PDF (type de contenu inattendu).",
    );
  }

  const blob = await response.blob();
  const signature = await readPdfSignature(blob);
  if (!signature.startsWith("%PDF-")) {
    throw new AnalystOpinionPreviewError(
      "Le fichier reçu ne contient pas la signature d’un PDF valide.",
    );
  }

  return {
    blob,
    opinionId: opinion.id,
    opinionVersion: opinion.version,
    opinionSha256: opinion.content_sha256,
    basePublicationSha256,
    warnings: readAnalystOpinionPreviewWarnings(response.headers),
  };
}

export function composeAnalystOpinion(
  investigationId: string,
  input: OpinionCompositionInput = {},
): Promise<OpinionDraftMutationResponse> {
  return postJson(
    `/api/investigations/${encodeURIComponent(investigationId)}/opinion/compose`,
    input,
  );
}

export function reviseAnalystOpinion(
  opinionId: string,
  input: ReviseOpinionInput,
): Promise<OpinionDraftMutationResponse> {
  return postJson(
    `/api/opinions/${encodeURIComponent(opinionId)}/revise`,
    input,
  );
}

export function editAnalystNote(
  opinionId: string,
  observationId: string,
  input: HumanNoteEditInput,
): Promise<HumanNoteEditResponse> {
  return postJson(
    `/api/opinions/${encodeURIComponent(opinionId)}/observations/${encodeURIComponent(observationId)}/edit`,
    input,
  );
}

export function rebaseAnalystOpinionToCurrentPublication(
  opinionId: string,
  input: { expected_version: number; expected_sha256: string },
): Promise<RebaseCurrentPublicationResponse> {
  return postJson(
    `/api/opinions/${encodeURIComponent(opinionId)}/rebase-current-publication`,
    input,
  );
}

export function approveAnalystOpinion(
  opinionId: string,
  input: ReviewOpinionInput,
): Promise<ApproveOpinionResponse> {
  return postJson(
    `/api/opinions/${encodeURIComponent(opinionId)}/approve`,
    input,
  );
}

export function requestAnalystOpinionChanges(
  opinionId: string,
  input: ReviewOpinionInput,
): Promise<RequestOpinionChangesResponse> {
  return postJson(
    `/api/opinions/${encodeURIComponent(opinionId)}/request-changes`,
    input,
  );
}

export function publishAnalystOpinion(
  opinionId: string,
  input: PublishOpinionInput,
): Promise<PublishOpinionResponse> {
  return postJson(
    `/api/opinions/${encodeURIComponent(opinionId)}/publish`,
    input,
  );
}

export function useAnalystOpinion(investigationId: string | null) {
  return useQuery({
    queryKey: analystOpinionQueryKeys.detail(investigationId ?? "none"),
    queryFn: () => getAnalystOpinion(investigationId ?? ""),
    enabled: Boolean(investigationId),
  });
}

function useOpinionMutation<TInput, TOutput>(
  mutationFn: (input: TInput) => Promise<TOutput>,
  investigationId: string,
) {
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn,
    onSuccess: () => {
      void queryClient.invalidateQueries({
        queryKey: analystOpinionQueryKeys.detail(investigationId),
      });
      void queryClient.invalidateQueries({
        queryKey: investigationQueryKeys.detail(investigationId),
      });
    },
  });
}

export function useComposeAnalystOpinion(investigationId: string) {
  return useOpinionMutation(
    (input: OpinionCompositionInput) =>
      composeAnalystOpinion(investigationId, input),
    investigationId,
  );
}

export function useReviseAnalystOpinion(investigationId: string) {
  return useOpinionMutation(
    (input: { opinionId: string } & ReviseOpinionInput) =>
      reviseAnalystOpinion(input.opinionId, {
        expected_version: input.expected_version,
        blocks: input.blocks,
        unresolved_points: input.unresolved_points,
        protocol_model_blob_id: input.protocol_model_blob_id,
        protocol_views: input.protocol_views,
        operator_figures: input.operator_figures,
      }),
    investigationId,
  );
}

export function useEditAnalystNote(investigationId: string) {
  return useOpinionMutation(
    (input: {
      opinionId: string;
      observationId: string;
      expected_version: number;
      text: string;
      reason: string;
    }) =>
      editAnalystNote(input.opinionId, input.observationId, {
        expected_version: input.expected_version,
        text: input.text,
        reason: input.reason,
      }),
    investigationId,
  );
}

export function useRebaseAnalystOpinionToCurrentPublication(
  investigationId: string,
) {
  return useOpinionMutation(
    (input: {
      opinionId: string;
      expected_version: number;
      expected_sha256: string;
    }) =>
      rebaseAnalystOpinionToCurrentPublication(input.opinionId, {
        expected_version: input.expected_version,
        expected_sha256: input.expected_sha256,
      }),
    investigationId,
  );
}

export function useApproveAnalystOpinion(investigationId: string) {
  return useOpinionMutation(
    (input: { opinionId: string } & ReviewOpinionInput) =>
      approveAnalystOpinion(input.opinionId, {
        version: input.version,
        expected_sha256: input.expected_sha256,
        reason: input.reason,
        bridge_drafting_gap_acknowledged:
          input.bridge_drafting_gap_acknowledged,
      }),
    investigationId,
  );
}

export function useRequestAnalystOpinionChanges(investigationId: string) {
  return useOpinionMutation(
    (input: { opinionId: string } & ReviewOpinionInput) =>
      requestAnalystOpinionChanges(input.opinionId, {
        version: input.version,
        expected_sha256: input.expected_sha256,
        reason: input.reason,
      }),
    investigationId,
  );
}

export function usePublishAnalystOpinion(investigationId: string) {
  return useOpinionMutation(
    (input: { opinionId: string } & PublishOpinionInput) =>
      publishAnalystOpinion(input.opinionId, {
        version: input.version,
        expected_base_publication_sha256:
          input.expected_base_publication_sha256,
        bridge_drafting_gap_acknowledged:
          input.bridge_drafting_gap_acknowledged,
      }),
    investigationId,
  );
}
