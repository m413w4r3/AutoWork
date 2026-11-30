import { ApiError } from "./editions";
import type { EditorialReadOnlyReason } from "./editorialReadOnly";
import type { PublicationDocumentArtifactWithV8 } from "./production";

export interface SubjectContentResponse {
  subject_id: string;
  run_id: string;
  pipeline_generation: number;
  artifact_id: string;
  artifact_version: number;
  artifact_input_hash: string;
  status: string;
  schema_version: string;
  publication_kind: "article" | "brief" | null;
  read_only_reason?: EditorialReadOnlyReason | null;
  canonical_content: PublicationDocumentArtifactWithV8;
}

export interface SubjectIndicatorResponse {
  id: string;
  artifact_type: string;
  display_value: string;
  normalized_value: string;
  indicator_status: string;
  source_ids: string[];
}

export interface SubjectAssetResponse {
  id: string;
  original_name: string;
  mime_type: string | null;
  sha256: string | null;
  size: number | null;
  origin: string;
  provenance: Record<string, string> | null;
  tlp: string;
  do_not_submit: boolean;
  external_llm_allowed: boolean;
}

export interface SubjectAssetsResponse {
  sources: SubjectAssetResponse[];
  samples: SubjectAssetResponse[];
}

export function getSubjectContent(
  subjectId: string,
): Promise<SubjectContentResponse | null> {
  return requestOrNull(
    `/api/subjects/${encodeURIComponent(subjectId)}/content`,
  );
}

export function subjectPublicationPdfUrl(subjectId: string): string {
  return `/api/subjects/${encodeURIComponent(subjectId)}/publication/pdf`;
}

export function getSubjectIndicators(
  subjectId: string,
): Promise<SubjectIndicatorResponse[]> {
  return request(`/api/subjects/${encodeURIComponent(subjectId)}/indicators`);
}

export function getSubjectAssets(
  subjectId: string,
): Promise<SubjectAssetsResponse | null> {
  return requestOrNull(`/api/subjects/${encodeURIComponent(subjectId)}/assets`);
}

async function request<T>(url: string): Promise<T> {
  const response = await fetch(url);
  if (response.ok) return (await response.json()) as T;
  throw await apiError(response);
}

async function requestOrNull<T>(url: string): Promise<T | null> {
  const response = await fetch(url);
  if (response.status === 404) return null;
  if (response.ok) return (await response.json()) as T;
  throw await apiError(response);
}

async function apiError(response: Response): Promise<ApiError> {
  const body = (await response.json().catch(() => null)) as {
    detail?:
      { code?: string; message?: string; [key: string]: unknown } | string;
  } | null;
  const detail = body?.detail;
  const message =
    typeof detail === "string"
      ? detail
      : detail?.message || "Le contenu du sujet est inaccessible.";
  const details =
    typeof detail === "object" && detail !== null
      ? Object.fromEntries(
          Object.entries(detail).filter(
            ([key]) => key !== "code" && key !== "message",
          ),
        )
      : null;
  return new ApiError(
    message,
    typeof detail === "object" && detail?.code
      ? detail.code
      : "subject_content_error",
    response.status,
    details,
  );
}
