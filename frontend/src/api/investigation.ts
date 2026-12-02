import {
  useInfiniteQuery,
  useMutation,
  useQuery,
  useQueryClient,
} from "@tanstack/react-query";

export type AnalystInvestigationStatus =
  | "queued"
  | "running"
  | "awaiting_review"
  | "completed"
  | "exhausted"
  | "failed"
  | "cancelled";

/** ADR-0011 D4: immutable authority over publishable prose. */
export type ProseAuthority = "legacy" | "bridge_only";

/** ADR-0011 D2/D4: `m24_workshop` requests a Bridge-only workshop. */
export type InvestigationCreationProfile = "legacy" | "m24_workshop";

export type InvestigationStopReason =
  | "agent_finished"
  | "budget_exhausted"
  | "no_new_information"
  | "user_interrupt"
  | "model_unavailable"
  | "permission_required"
  | "submission_needs_review";

export type FindingKind =
  | "new_sample"
  | "infection_chain"
  | "capability"
  | "network_behaviour"
  | "claim_verification"
  | "detection";

export type FindingAssessment =
  "supported" | "refuted" | "qualified" | "inconclusive";

export type FindingNovelty =
  | "new_to_article"
  | "already_documented_but_new_detail"
  | "claim_correction"
  | "not_confirmed";

export type EvidenceKind =
  | "vt_file_report"
  | "vt_relationship"
  | "vt_behaviour"
  | "shodan_observation"
  | "binary_analysis"
  | "binary_string"
  | "yara_match"
  | "negative_result"
  | "claim_source"
  | "other";

export type SampleOrigin =
  "seed" | "vt_pivot" | "relationship" | "behavior" | "manual";

export type SampleQualification =
  "candidate" | "related" | "confirmed" | "rejected" | "uncertain";

export type BudgetDimension =
  | "bridge_turns"
  | "vt_units"
  | "shodan_credits"
  | "downloads"
  | "tool_seconds"
  | "context_tokens"
  | "context_bytes";

export type ToolInvocationStatus =
  | "pending"
  | "running"
  | "succeeded"
  | "empty"
  | "unavailable"
  | "policy_denied"
  | "needs_review"
  | "failed"
  | "partial";

export type InvocationReconciliationOutcome =
  | "executed_with_result"
  | "executed_empty_response"
  | "transport_error"
  | "external_result_unknown"
  | "result_unavailable"
  | "reconciled_without_result"
  | "not_executed"
  | "abandon";

export interface InvocationReconciliationResponse {
  invocation_id: string;
  status: ToolInvocationStatus;
  version: number;
  outcome: InvocationReconciliationOutcome;
  response_refs: string[];
}

export function reconcileInvestigationInvocation(
  investigationId: string,
  invocationId: string,
  input: {
    expected_version: number;
    outcome: InvocationReconciliationOutcome;
    reason: string;
    response_refs: string[];
  },
  idempotencyKey: string,
): Promise<InvocationReconciliationResponse> {
  return postJson<InvocationReconciliationResponse>(
    `/api/investigations/${encodeURIComponent(investigationId)}/invocations/${encodeURIComponent(invocationId)}/reconcile`,
    input,
    idempotencyKey,
  );
}

export interface InvestigationAgendaItem {
  question: string;
  potential: number;
  rank: number;
}

export type HypothesisStatus = "open" | "supported" | "refuted" | "abandoned";

export interface InvestigationHypothesis {
  id: string;
  statement: string;
  status: HypothesisStatus;
  evidence_refs: string[];
  finding_refs: string[];
}

export interface InvestigationFinding {
  id: string;
  logical_id: string;
  current_version_id: string;
  version: number;
  revision_chain: Array<{
    id: string;
    version: number;
    created_at: string;
  }>;
  kind: FindingKind;
  assessment: FindingAssessment;
  novelty: FindingNovelty | null;
  statement: string;
  scope: string;
  limitations: string[];
  observation_refs: string[];
  claim_refs: string[];
  created_at: string;
}

export interface InvestigationObservation {
  id: string;
  kind: EvidenceKind;
  sha256: string;
  source: string;
  source_version: string;
  observed_at: string;
  object_type: string;
  object_id: string;
  limitations: string[];
  invocation_ref: string | null;
}

export interface InvestigationSampleAssociation {
  id: string;
  sample_sha256: string;
  origin: SampleOrigin;
  qualification: SampleQualification;
  related_sample_sha256: string[];
  version: number;
}

export interface InvestigationSampleSheetObservationRef {
  observation_id: string;
  kind: EvidenceKind;
  source: string;
}

export interface InvestigationSampleSheetFindingRef {
  finding_id: string;
  version: number;
  kind: FindingKind;
  assessment: FindingAssessment;
}

export interface InvestigationSampleSheetOperation {
  invocation_id: string;
  status: ToolInvocationStatus;
  observation_refs: string[];
}

export interface InvestigationSampleSheetEntry {
  sample_sha256: string;
  sample_type: "sample";
  display_name: string | null;
  file_extension: string | null;
  hash_aliases: Array<{
    hash_type: "md5" | "sha1" | "sha256";
    value: string;
  }>;
  identity_details_visible: boolean;
  acquisition_status: string;
  archive_status: string;
  associations: Array<{
    association_id: string;
    qualification: SampleQualification;
    version: number;
  }>;
  static_observations: InvestigationSampleSheetObservationRef[];
  yara_observations: InvestigationSampleSheetObservationRef[];
  vt_observations: InvestigationSampleSheetObservationRef[];
  findings: InvestigationSampleSheetFindingRef[];
  pcap_status: string;
  pcap_operations: InvestigationSampleSheetOperation[];
}

export type OpinionBlockType =
  | "key_findings"
  | "additional_samples"
  | "infection_chain_and_capabilities"
  | "network_and_infrastructure"
  | "claim_verification"
  | "proposed_detections"
  | "uncertainties_and_next_leads";

export type OpinionQualification = "fact" | "inference" | "hypothesis";

export interface InvestigationOpinionBlock {
  type: OpinionBlockType;
  text: string;
  finding_refs: string[];
  evidence_refs: string[];
  qualification: OpinionQualification;
  certainty: number;
}

export interface InvestigationOpinionDraft {
  id: string;
  version: number;
  status: "draft" | "approved" | "rejected";
  content_sha256: string;
  blocks: InvestigationOpinionBlock[];
  unresolved_points: string[];
  created_at: string;
}

export interface BudgetDimensionView {
  limit: number | null;
  consumed: number;
  reserved: number;
  remaining: number | null;
}

export interface BlockedInvestigationDecision {
  code: string;
  tool_name: string | null;
}

export interface InvestigationView {
  id: string;
  subject_id: string;
  production_run_id: string;
  synthesis_artifact_id: string;
  synthesis_sha256: string;
  status: AnalystInvestigationStatus;
  prose_authority: ProseAuthority;
  version: number;
  stop_reason: InvestigationStopReason | null;
  agenda: InvestigationAgendaItem[];
  hypotheses: InvestigationHypothesis[];
  findings: InvestigationFinding[];
  observations: InvestigationObservation[];
  sample_associations: InvestigationSampleAssociation[];
  sample_sheet?: InvestigationSampleSheetEntry[];
  sample_sheet_restriction_inventory_complete?: boolean;
  opinion_draft: InvestigationOpinionDraft | null;
  budget: Record<BudgetDimension, BudgetDimensionView>;
  blocked_decisions: BlockedInvestigationDecision[];
  available_tools: string[];
  unavailable_tools: string[];
  unavailable_tool_reasons: Record<string, string>;
  envelope_approved: boolean;
  allowed_providers: string[];
  acquire_hits_allowed: boolean;
}

export interface InvestigationObservationPage {
  investigation_id: string;
  items: InvestigationObservation[];
  total: number;
  next_cursor: string | null;
  has_more: boolean;
}

export interface InvestigationSummary extends Pick<
  InvestigationView,
  | "id"
  | "subject_id"
  | "production_run_id"
  | "synthesis_artifact_id"
  | "synthesis_sha256"
  | "status"
  | "version"
  | "stop_reason"
> {
  updated_at: string;
}

export interface InvestigationActionResponse {
  investigation: InvestigationView;
  job_id: string | null;
  idempotent_replay: boolean;
}

interface HumanFindingWriteFields {
  expected_version: number;
  expected_sha256?: string;
  assessment: FindingAssessment;
  statement: string;
  subject_ref?: string;
  observation_refs: string[];
  claim_refs: string[];
  novelty: FindingNovelty | null;
  scope: string;
  limitations: string[];
}

export type HumanFindingWriteRequest = HumanFindingWriteFields &
  (
    | { action: "propose"; kind: FindingKind }
    | {
        action: "revise";
        finding_id: string;
        expected_finding_version: number;
      }
  );

export interface HumanFindingWriteResponse {
  schema: "investigation-operator-tool-invocation.v1";
  investigation_id: string;
  working_state_version: number;
  working_state_sha256: string;
  idempotent_replay: boolean;
  invocation: {
    id: string;
    tool_name: string;
    schema_version: string;
    status: ToolInvocationStatus;
    version: number;
    response_refs: string[];
    error_code: string | null;
  };
  job_id: string | null;
  advisor_output: Record<string, unknown> | null;
  advisor_output_not_replayed: boolean;
  output: {
    [key: string]: unknown;
    data?: {
      [key: string]: unknown;
      result?: {
        finding_id?: string;
        finding_version?: number;
        assessment_recorded?: FindingAssessment;
        assessment_downgrade_code?: string | null;
      };
      error_code?: string;
    };
  };
  reconciliation: unknown;
}

export interface InvestigationStartInput {
  production_run_id: string;
  synthesis_artifact_id: string;
  synthesis_sha256: string;
  execution_mode?: "bridge_led" | "operator_led";
  creation_profile?: InvestigationCreationProfile;
}

export interface InvestigationActionInput {
  expected_version: number;
}

export interface CitationViolationPayload {
  code: string;
  block_type: string;
  reference_id: string | null;
  message: string;
}

export interface SampleComparisonSummary {
  blob_id: string;
  sha256: string;
  schema_version: string;
  status: string;
  sample_sha256s: string[];
  sample_count: number;
  feature_count: number;
  limits: Record<string, unknown>;
  warnings: string[];
}

export interface OmittedSampleComparison {
  observation_id: string;
  size_bytes: number;
  reason: "exceeds_read_limit";
}

export interface SampleComparisonFeature {
  feature_key: string;
  kind: string;
  value: string;
  encoding: string | null;
  feature_class: string;
  rank: number;
  support: {
    positive: number;
    positive_sample_count: number;
    corpus: number;
    corpus_sample_count: number;
    goodware_occurrence_count: number | null;
    goodware_prevalence_status: string;
    comparison_exclusive: boolean;
  };
  sample_presence: Array<{
    sample_sha256: string;
    present: boolean;
    measured: boolean;
    selected: boolean;
    qualification: string;
    offsets: number[];
    function_offsets: number[];
    sources: Array<Record<string, unknown>>;
  }>;
  rejection_reasons: string[];
  rationale: string[];
}

export interface SampleComparisonDetail extends SampleComparisonSummary {
  investigation_id: string;
  corpus_snapshot_sha256: string;
  features: SampleComparisonFeature[];
  features_truncated: boolean;
  provenance: {
    extractor_versions: Array<Record<string, unknown>>;
    policy: Record<string, unknown>;
  };
  recommended_next_tests: string[];
}

export interface HypothesisEvidence {
  id: string;
  statement: string;
  status: "open" | "supported" | "refuted" | "abandoned";
  findings: Array<{
    id: string;
    kind: string;
    assessment: FindingAssessment;
    statement: string;
    observation_refs: string[];
    limitations: string[];
    contradictory: boolean;
  }>;
  observations: Array<{
    id: string;
    kind: EvidenceKind;
    sha256: string;
    source: string;
    source_version: string;
    observed_at: string;
    limitations: string[];
  }>;
  contradictions: Array<{
    id: string;
    kind: string;
    assessment: FindingAssessment;
    statement: string;
    observation_refs: string[];
    limitations: string[];
    contradictory: boolean;
  }>;
}

export interface ProtocolModelSummary {
  blob_id: string;
  sha256: string;
  schema_version: string;
  model_version: string;
  protocol: string | null;
  transport: string;
  validation_status: string;
  family_assurance: string;
  sample_sha256s: string[];
  message_count: number;
  field_count: number;
  transition_count: number;
}

export interface ProtocolModelDetail {
  blob_id: string;
  sha256: string;
  model: {
    messages: Array<Record<string, unknown>>;
    fields: Array<Record<string, unknown>>;
    transitions: Array<Record<string, unknown>>;
    limitations: string[];
    [key: string]: unknown;
  };
  truncated: Record<string, boolean>;
}

export type ProtocolDiagramKind =
  "sequence" | "state_machine" | "message_format";

export interface ProtocolDiagramPreview {
  kind: ProtocolDiagramKind;
  status: "ready" | "insufficient_evidence";
  title: string;
  limitations: string[];
  asset_sha256: string;
  svg: { mime_type: string; sha256: string; data_url: string };
  png_preview: { mime_type: string; sha256: string; data_url: string };
}

export interface InvestigationRetrohuntView {
  investigation_id: string;
  subject_id: string;
  maximum_slots: 2;
  consumed_slots: number;
  remaining_slots: number;
  jobs: Array<{
    reservation_id: string;
    slot: number;
    status: string;
    version: number;
    updated_at: string;
    has_provider_job: boolean;
  }>;
}

export class InvestigationApiError extends Error {
  constructor(
    message: string,
    public readonly code: string,
    public readonly status: number,
    public readonly details: Record<string, unknown> | null = null,
  ) {
    super(message);
    this.name = "InvestigationApiError";
  }
}

function isRecord(value: unknown): value is Record<string, unknown> {
  return typeof value === "object" && value !== null && !Array.isArray(value);
}

export async function investigationRequest<T>(
  url: string,
  init?: RequestInit,
): Promise<T> {
  const response = await fetch(url, init);
  if (response.ok) {
    if (response.status === 204) return undefined as T;
    return (await response.json()) as T;
  }

  const body: unknown = await response.json().catch(() => null);
  const detail = isRecord(body) ? body.detail : undefined;
  const detailRecord = isRecord(detail) ? detail : null;
  const code =
    typeof detailRecord?.code === "string"
      ? detailRecord.code
      : "investigation_api_error";
  const message =
    typeof detail === "string"
      ? detail
      : typeof detailRecord?.message === "string"
        ? detailRecord.message
        : `La requête d’enquête a échoué (${code}).`;
  throw new InvestigationApiError(message, code, response.status, detailRecord);
}

export function createIdempotencyKey(): string {
  const randomUuid = globalThis.crypto?.randomUUID?.();
  return (
    randomUuid ?? `ui-${Date.now()}-${Math.random().toString(16).slice(2)}`
  );
}

function postJson<T>(url: string, payload: unknown, idempotencyKey: string) {
  return investigationRequest<T>(url, {
    method: "POST",
    headers: {
      "Content-Type": "application/json",
      "Idempotency-Key": idempotencyKey,
    },
    body: JSON.stringify(payload),
  });
}

export const investigationQueryKeys = {
  subject: (subjectId: string) =>
    ["subject-investigations", subjectId] as const,
  detail: (investigationId: string) =>
    ["investigation", investigationId] as const,
  observations: (investigationId: string) =>
    ["investigation-observations", investigationId] as const,
  sampleComparisons: (investigationId: string) =>
    ["investigation-sample-comparisons", investigationId] as const,
  sampleComparison: (investigationId: string, blobId: string) =>
    ["investigation-sample-comparison", investigationId, blobId] as const,
  hypotheses: (investigationId: string) =>
    ["investigation-hypotheses", investigationId] as const,
  protocolModels: (investigationId: string) =>
    ["investigation-protocol-models", investigationId] as const,
  protocolModel: (investigationId: string, blobId: string) =>
    ["investigation-protocol-model", investigationId, blobId] as const,
  protocolDiagrams: (investigationId: string, blobId: string) =>
    ["investigation-protocol-diagrams", investigationId, blobId] as const,
  retrohunt: (investigationId: string) =>
    ["investigation-retrohunt", investigationId] as const,
};

export function listSubjectInvestigations(
  subjectId: string,
): Promise<InvestigationSummary[]> {
  return investigationRequest(
    `/api/subjects/${encodeURIComponent(subjectId)}/investigations`,
  );
}

export function getInvestigation(
  investigationId: string,
): Promise<InvestigationView> {
  return investigationRequest(
    `/api/investigations/${encodeURIComponent(investigationId)}`,
  );
}

export function writeHumanInvestigationFinding(
  investigationId: string,
  input: HumanFindingWriteRequest,
  idempotencyKey: string,
): Promise<HumanFindingWriteResponse> {
  return postJson(
    `/api/investigations/${encodeURIComponent(investigationId)}/findings`,
    input,
    idempotencyKey,
  );
}

export function getInvestigationObservations(
  investigationId: string,
  params: { cursor?: string; limit?: number } = {},
): Promise<InvestigationObservationPage> {
  const search = new URLSearchParams();
  if (params.cursor !== undefined) search.set("cursor", params.cursor);
  if (params.limit !== undefined) search.set("limit", String(params.limit));
  const query = search.size > 0 ? `?${search.toString()}` : "";
  return investigationRequest(
    `/api/investigations/${encodeURIComponent(investigationId)}/evidence-observations${query}`,
  );
}

export function useInvestigationObservationPages(investigationId: string | null) {
  return useInfiniteQuery({
    queryKey: investigationQueryKeys.observations(investigationId ?? "none"),
    queryFn: ({ pageParam }) =>
      getInvestigationObservations(investigationId ?? "", {
        cursor: pageParam ?? undefined,
        limit: 1_000,
      }),
    initialPageParam: null as string | null,
    getNextPageParam: (lastPage) =>
      lastPage.has_more ? (lastPage.next_cursor ?? undefined) : undefined,
    enabled: Boolean(investigationId),
  });
}

export function listSampleComparisons(investigationId: string): Promise<{
  investigation_id: string;
  comparisons: SampleComparisonSummary[];
  truncated: boolean;
  omitted_comparisons?: OmittedSampleComparison[];
  omitted_comparisons_truncated?: boolean;
}> {
  return investigationRequest(
    `/api/investigations/${encodeURIComponent(investigationId)}/sample-comparisons`,
  );
}

export function getSampleComparison(
  investigationId: string,
  blobId: string,
): Promise<SampleComparisonDetail> {
  return investigationRequest(
    `/api/investigations/${encodeURIComponent(investigationId)}/sample-comparisons/${encodeURIComponent(blobId)}`,
  );
}

export function getInvestigationHypotheses(
  investigationId: string,
): Promise<{ investigation_id: string; hypotheses: HypothesisEvidence[] }> {
  return investigationRequest(
    `/api/investigations/${encodeURIComponent(investigationId)}/hypotheses`,
  );
}

export function listProtocolModels(investigationId: string): Promise<{
  investigation_id: string;
  models: ProtocolModelSummary[];
  truncated: boolean;
}> {
  return investigationRequest(
    `/api/investigations/${encodeURIComponent(investigationId)}/protocol-models`,
  );
}

export function getProtocolModel(
  investigationId: string,
  blobId: string,
): Promise<ProtocolModelDetail> {
  return investigationRequest(
    `/api/investigations/${encodeURIComponent(investigationId)}/protocol-models/${encodeURIComponent(blobId)}`,
  );
}

export function getProtocolDiagrams(
  investigationId: string,
  blobId: string,
): Promise<{
  investigation_id: string;
  model_blob_id: string;
  model_sha256: string;
  diagrams: ProtocolDiagramPreview[];
}> {
  return investigationRequest(
    `/api/investigations/${encodeURIComponent(investigationId)}/protocol-models/${encodeURIComponent(blobId)}/diagrams`,
  );
}

export function getInvestigationRetrohunt(
  investigationId: string,
): Promise<InvestigationRetrohuntView> {
  return investigationRequest(
    `/api/investigations/${encodeURIComponent(investigationId)}/retrohunt`,
  );
}

export function startInvestigation(
  subjectId: string,
  input: InvestigationStartInput,
  idempotencyKey: string,
): Promise<InvestigationActionResponse> {
  return postJson(
    `/api/subjects/${encodeURIComponent(subjectId)}/investigations`,
    input,
    idempotencyKey,
  );
}

export function resumeInvestigation(
  investigationId: string,
  input: InvestigationActionInput,
  idempotencyKey: string,
): Promise<InvestigationActionResponse> {
  return postJson(
    `/api/investigations/${encodeURIComponent(investigationId)}/resume`,
    input,
    idempotencyKey,
  );
}

export function interruptInvestigation(
  investigationId: string,
  input: InvestigationActionInput,
  idempotencyKey: string,
): Promise<InvestigationActionResponse> {
  return postJson(
    `/api/investigations/${encodeURIComponent(investigationId)}/interrupt`,
    input,
    idempotencyKey,
  );
}

export function useSubjectInvestigations(subjectId: string) {
  return useQuery({
    queryKey: investigationQueryKeys.subject(subjectId),
    queryFn: () => listSubjectInvestigations(subjectId),
    enabled: Boolean(subjectId),
  });
}

export function useInvestigation(investigationId: string | null) {
  return useQuery({
    queryKey: investigationQueryKeys.detail(investigationId ?? "none"),
    queryFn: () => getInvestigation(investigationId ?? ""),
    enabled: Boolean(investigationId),
  });
}

export function useWriteHumanInvestigationFinding() {
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: async (input: {
      investigationId: string;
      request: HumanFindingWriteRequest;
    }) => {
      const response = await writeHumanInvestigationFinding(
        input.investigationId,
        input.request,
        createIdempotencyKey(),
      );
      if (response.invocation.status !== "succeeded") {
        const code =
          response.invocation.error_code ??
          response.output.data?.error_code ??
          "finding_write_not_succeeded";
        throw new InvestigationApiError(code, code, 422);
      }
      return response;
    },
    onSuccess: (response) => {
      void queryClient.invalidateQueries({
        queryKey: investigationQueryKeys.detail(response.investigation_id),
      });
      void queryClient.invalidateQueries({
        queryKey: ["investigation-activity", response.investigation_id],
      });
    },
  });
}

export function useSampleComparisons(investigationId: string) {
  return useQuery({
    queryKey: investigationQueryKeys.sampleComparisons(investigationId),
    queryFn: () => listSampleComparisons(investigationId),
    enabled: Boolean(investigationId),
  });
}

export function useSampleComparison(investigationId: string, blobId: string) {
  return useQuery({
    queryKey: investigationQueryKeys.sampleComparison(investigationId, blobId),
    queryFn: () => getSampleComparison(investigationId, blobId),
    enabled: Boolean(investigationId && blobId),
  });
}

export function useInvestigationHypotheses(investigationId: string) {
  return useQuery({
    queryKey: investigationQueryKeys.hypotheses(investigationId),
    queryFn: () => getInvestigationHypotheses(investigationId),
    enabled: Boolean(investigationId),
  });
}

export function useProtocolModels(investigationId: string) {
  return useQuery({
    queryKey: investigationQueryKeys.protocolModels(investigationId),
    queryFn: () => listProtocolModels(investigationId),
    enabled: Boolean(investigationId),
  });
}

export function useProtocolModel(investigationId: string, blobId: string) {
  return useQuery({
    queryKey: investigationQueryKeys.protocolModel(investigationId, blobId),
    queryFn: () => getProtocolModel(investigationId, blobId),
    enabled: Boolean(investigationId && blobId),
  });
}

export function useProtocolDiagrams(investigationId: string, blobId: string) {
  return useQuery({
    queryKey: investigationQueryKeys.protocolDiagrams(investigationId, blobId),
    queryFn: () => getProtocolDiagrams(investigationId, blobId),
    enabled: Boolean(investigationId && blobId),
  });
}

export function useInvestigationRetrohunt(investigationId: string) {
  return useQuery({
    queryKey: investigationQueryKeys.retrohunt(investigationId),
    queryFn: () => getInvestigationRetrohunt(investigationId),
    enabled: Boolean(investigationId),
  });
}

export function useStartInvestigation(subjectId: string) {
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: (input: InvestigationStartInput) =>
      startInvestigation(subjectId, input, createIdempotencyKey()),
    onSuccess: (result) => {
      queryClient.setQueryData(
        investigationQueryKeys.detail(result.investigation.id),
        result.investigation,
      );
      void queryClient.invalidateQueries({
        queryKey: investigationQueryKeys.subject(subjectId),
      });
    },
  });
}

function useInvestigationAction(
  action: typeof resumeInvestigation | typeof interruptInvestigation,
) {
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: (
      input: { investigationId: string } & InvestigationActionInput,
    ) =>
      action(
        input.investigationId,
        { expected_version: input.expected_version },
        createIdempotencyKey(),
      ),
    onSuccess: (result) => {
      queryClient.setQueryData(
        investigationQueryKeys.detail(result.investigation.id),
        result.investigation,
      );
      void queryClient.invalidateQueries({
        queryKey: investigationQueryKeys.detail(result.investigation.id),
      });
      void queryClient.invalidateQueries({
        queryKey: ["investigation-activity", result.investigation.id],
      });
      void queryClient.invalidateQueries({
        queryKey: investigationQueryKeys.subject(
          result.investigation.subject_id,
        ),
      });
    },
  });
}

export function useResumeInvestigation() {
  return useInvestigationAction(resumeInvestigation);
}

export function useInterruptInvestigation() {
  return useInvestigationAction(interruptInvestigation);
}
