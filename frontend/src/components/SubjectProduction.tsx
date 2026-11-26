import { useQuery, useMutation, useQueryClient } from "@tanstack/react-query";
import { useState } from "react";
import {
  getSubjectProductionRepairs,
  getSubjectProductionRuns,
  rebuildSubjectReferences,
  resumeProduction,
  retryProductionStage,
  startProductionBatch,
} from "../api/production";
import { cancelProductionRun } from "../api/publication";
import { ApiError } from "../api/editions";
import type {
  ExtractionRejection,
  ExtractionRejections,
  ProductionRunSummary,
  ProductionRoutingSource,
  ProductionStatus,
  StageStatus,
} from "../api/production";
import {
  formatProductionWarning,
  getBlockingSources,
  getSkippedSources,
  type PresentedProductionWarning,
} from "./productionFormatting";
import { ReconciliationPanel } from "../features/edition-workflow/ReconciliationPanel";
import { subjectProductionQuery } from "../features/production/subjectProductionQuery";
import { ExtractionProgressView } from "./ExtractionProgress";
import { ProductionStageCard } from "./ProductionStageCard";
import { ProductionStateTransfer } from "./ProductionStateTransfer";
import { ProductionRoutingDetails } from "../features/production/ProductionRoutingDetails";
import { UnarchivedSourceContentAction } from "./UnarchivedSourceContentAction";
import {
  STAGE_LABELS,
  STATUS_LABELS,
  productionErrorMessage,
  productionIssueMessage,
  retryTransientProductionFailure,
} from "../features/production/productionLabels";
import { RETRYABLE_PRODUCTION_STAGES } from "../features/production/productionStages";
import { Link } from "../routing";
import {
  safeHttpHref,
  sanitizeTextForDisplay,
  sanitizeUrlForDisplay,
} from "../urlDisplay";

interface SubjectProductionProps {
  subjectId: string;
  editionId: string;
  routing?: ProductionStatus["routing"] | null;
  routingRunId?: string;
  onClose?: () => void;
}

// Resume plans name artifact stages, whose vocabulary differs from the
// pipeline's on the last stage only: the assembly stage produces "publication".
const STAGE_ARTIFACT_LABELS: Record<string, string> = {
  references: "les références",
  extraction: "l’extraction",
  relevance_projection: "le périmètre des preuves",
  synthesis: "la synthèse",
  editorial_enrichment: "l’enrichissement éditorial",
  publication: "l’assemblage",
};

type RetryStage = (typeof RETRYABLE_PRODUCTION_STAGES)[number];

const RETRY_DESCRIPTIONS: Record<RetryStage, string> = {
  sources: "Les sources et toutes les étapes suivantes seront recalculées.",
  references:
    "Les références et toutes les étapes suivantes seront recalculées. Les sources existantes seront conservées.",
  extraction:
    "L’extraction et toutes les étapes suivantes seront recalculées. Les références existantes seront conservées.",
  relevance_projection:
    "Le périmètre des preuves et toutes les étapes suivantes seront recalculés. Les références et l’extraction existantes seront conservées.",
  synthesis:
    "La synthèse et toutes les étapes suivantes seront recalculées. Les références existantes seront conservées.",
  editorial_enrichment:
    "L’enrichissement éditorial et l’assemblage seront recalculés. Les références, l’extraction et la synthèse existantes seront conservées.",
  assembly:
    "L’assemblage sera recalculé. Les références existantes seront conservées.",
};

const RETRY_BLOCKED_ERROR_CODES = new Set([
  "publication_routing_needs_review",
  "brief_chronology_unavailable",
  "model_submission_reconciliation_required",
]);

const SYNTHESIS_CORRECTION_RETRY_ERROR_CODES = new Set([
  "synthesis_output_invalid",
  "synthesis_correction_context_too_large",
  "synthesis_correction_changed_untargeted_content",
  "synthesis_corrective_parent_identity_mismatch",
  "synthesis_corrective_parent_raw_output_hash_mismatch",
]);

function isBlockingRoutingSource(source: ProductionRoutingSource): boolean {
  if (source.remaining_control_code === "no_routing_block") return false;
  if (source.remaining_control_code === "human_review_required") return true;
  return source.criticality === "critical";
}

function groupGenericWarnings(
  warnings: PresentedProductionWarning[],
): Array<{ message: string; warnings: PresentedProductionWarning[] }> {
  const groups = new Map<string, PresentedProductionWarning[]>();
  for (const warning of warnings) {
    const group = groups.get(warning.message);
    if (group) group.push(warning);
    else groups.set(warning.message, [warning]);
  }
  return [...groups].map(([message, entries]) => ({
    message,
    warnings: entries,
  }));
}

const SENSITIVE_DIAGNOSTIC_FIELDS = new Set([
  "token",
  "key",
  "apikey",
  "api_key",
  "access_token",
  "signature",
  "sig",
  "expires",
  "password",
  "secret",
]);

function safeDiagnosticValue(
  value: unknown,
  depth = 0,
  fieldName = "",
): unknown {
  const normalizedFieldName = fieldName.toLowerCase();
  if (
    SENSITIVE_DIAGNOSTIC_FIELDS.has(normalizedFieldName) ||
    normalizedFieldName.startsWith("x-amz-") ||
    normalizedFieldName.startsWith("x-goog-")
  ) {
    return "[masqué]";
  }
  if (typeof value === "string") {
    return sanitizeTextForDisplay(value);
  }
  if (
    typeof value === "number" ||
    typeof value === "boolean" ||
    value === null
  ) {
    return value;
  }
  if (depth >= 4) return "[détails imbriqués omis]";
  if (Array.isArray(value)) {
    return value
      .slice(0, 20)
      .map((entry) => safeDiagnosticValue(entry, depth + 1));
  }
  if (typeof value === "object") {
    return Object.fromEntries(
      Object.entries(value)
        .slice(0, 20)
        .map(([key, entry]) => [
          key,
          safeDiagnosticValue(entry, depth + 1, key),
        ]),
    );
  }
  return "[valeur omise]";
}

function stageDetail(
  stage: string,
  entry: StageStatus | undefined,
): string | undefined {
  if (!entry) return undefined;
  if (stage === "sources" && entry.archived_sources !== undefined) {
    return `${entry.archived_sources} archivée(s)`;
  }
  if (stage === "extraction") return entry.detail;
  return undefined;
}

function stageArtifactHref(subjectId: string, stage: string): string {
  const artifactStage = stage === "assembly" ? "publication" : stage;
  return `/subjects/${subjectId}/production/artifacts/${artifactStage}`;
}

function orderedRejectedItems(
  rejections: ExtractionRejections | null | undefined,
): ExtractionRejection[] {
  const sourceEntries = rejections?.q2_source_evidence_rejections ?? [];
  const ruleEntries =
    rejections?.q2_rejected_rules && rejections.q2_rejected_rules.length > 0
      ? rejections.q2_rejected_rules
      : sourceEntries.filter((entry) => entry.proposal_kind === "rule");
  return [
    ...ruleEntries,
    ...sourceEntries.filter((entry) => entry.proposal_kind !== "rule"),
  ];
}

function groupRejectedItems(
  entries: ExtractionRejection[],
): Array<[string, ExtractionRejection[]]> {
  const groups = new Map<string, ExtractionRejection[]>();
  for (const entry of entries) {
    const sourceId = entry.source_id || "Source inconnue";
    const group = groups.get(sourceId);
    if (group) group.push(entry);
    else groups.set(sourceId, [entry]);
  }
  return [...groups.entries()].sort(([, left], [, right]) => {
    const leftHasRule = left.some((entry) => entry.proposal_kind === "rule");
    const rightHasRule = right.some((entry) => entry.proposal_kind === "rule");
    return Number(rightHasRule) - Number(leftHasRule);
  });
}

function issueCopy(
  status: string,
  errorCode: string | null,
  blockingSourceCount: number,
): string {
  const specificMessage = productionIssueMessage(errorCode);
  if (specificMessage) return specificMessage;
  if (errorCode === "imported_production_state") {
    return "État restauré — références, extraction et synthèse sont disponibles. L’assemblage n’a pas été rejoué.";
  }
  if (errorCode === "extraction_core_source_failed") {
    return blockingSourceCount > 0
      ? "source CORE non analysée"
      : "Une source CORE n’a pas d’extraction vérifiée.";
  }
  if (errorCode === "model_needs_review") {
    return "Le modèle demande une revue avant poursuite.";
  }
  if (errorCode === "synthesis_validation_failed") {
    return "Validation de synthèse échouée — consultez les détails de l’étape.";
  }
  if (errorCode === "editorial_enrichment_empty_after_rejections") {
    return "Toutes les tables, tous les diagrammes et toutes les figures proposés ont été rejetés. Vérifiez l’enrichissement éditorial avant de poursuivre.";
  }
  return status === "needs_review"
    ? "Intervention requise — vérifiez cette étape avant de poursuivre."
    : "Échec de l’étape — consultez ses détails.";
}

function ProductionRunHistory({
  runs,
  isLoading,
}: {
  runs: ProductionRunSummary[] | undefined;
  isLoading: boolean;
}) {
  const entries = Array.isArray(runs) ? runs : [];
  return (
    <section
      className="production-run-history"
      aria-labelledby="production-run-history-heading"
    >
      <h3 id="production-run-history-heading">Historique des runs</h3>
      {isLoading ? <p role="status">Chargement de l’historique…</p> : null}
      {!isLoading && entries.length === 0 ? (
        <p className="empty-state">Aucun run de production.</p>
      ) : null}
      {entries.length > 0 ? (
        <ol>
          {entries.map((run) => (
            <li key={run.run_id}>
              Run {run.run_number} — {STATUS_LABELS[run.status]} —{" "}
              {STAGE_LABELS[run.current_stage]}
            </li>
          ))}
        </ol>
      ) : null}
    </section>
  );
}

export function SubjectProduction({
  subjectId,
  editionId,
  routing,
  routingRunId,
  onClose,
}: SubjectProductionProps) {
  const {
    data: status,
    isLoading,
    error,
    refetch,
  } = useQuery(subjectProductionQuery(subjectId));
  const runs = useQuery({
    queryKey: ["production-runs", subjectId],
    queryFn: () => getSubjectProductionRuns(subjectId),
  });
  const repairs = useQuery({
    queryKey: ["production-repairs", subjectId],
    queryFn: () => getSubjectProductionRepairs(subjectId),
    enabled: Boolean(status),
    staleTime: 30_000,
  });
  const queryClient = useQueryClient();
  const [startIdempotencyKey, setStartIdempotencyKey] = useState<string | null>(
    null,
  );
  const [confirmReferenceRebuild, setConfirmReferenceRebuild] = useState(false);
  const [referenceRebuildMessage, setReferenceRebuildMessage] = useState<
    string | null
  >(null);

  const referenceRebuildMutation = useMutation({
    mutationFn: () => rebuildSubjectReferences(subjectId, { resume: true }),
    onSuccess: async (result) => {
      setConfirmReferenceRebuild(false);
      setReferenceRebuildMessage(
        result.resume_error
          ? "Références reconstruites ; la reprise a échoué : relancez la production."
          : "Références reconstruites ; la production reprend à l’extraction.",
      );
      await Promise.all([
        queryClient.invalidateQueries({ queryKey: ["production", subjectId] }),
        queryClient.invalidateQueries({
          queryKey: ["production-repairs", subjectId],
        }),
      ]);
    },
  });

  const retryStageMutation = useMutation({
    mutationFn: (stage: RetryStage) => retryProductionStage(subjectId, stage),
    onSuccess: () => refetch(),
  });

  const cancelMutation = useMutation({
    mutationFn: (runId: string) => cancelProductionRun(runId),
    onSuccess: () => {
      void refetch();
      setTimeout(() => onClose?.(), 1000);
    },
  });

  const resumeMutation = useMutation({
    mutationFn: () => resumeProduction(subjectId),
    onSuccess: () => void refetch(),
  });

  const startMutation = useMutation({
    mutationFn: (idempotencyKey: string) =>
      startProductionBatch(editionId, [subjectId], idempotencyKey),
    retry: retryTransientProductionFailure,
    onSuccess: () => {
      setStartIdempotencyKey(null);
      void refetch();
    },
  });

  if (isLoading)
    return <p role="status">Chargement de l’état de production…</p>;
  if (error)
    return (
      <p className="error-message" role="alert">
        L’état de production est inaccessible :{" "}
        {sanitizeTextForDisplay(String(error))}
      </p>
    );

  // A failed run remains visible: its failed stage and recovery path matter.
  const restartable = !status || status.status === "cancelled";
  // A run owned by an edition batch is repaired through that batch's review.
  // A new one-subject batch started here would not repair the batch item the
  // review reads, so the page does not offer it.
  const batchOwned = Boolean(status?.batch_id);
  // Cancellation stops the pipeline without deleting anything, so a cancelled
  // run is continued from its first incomplete stage — inside its batch when
  // it has one. Only the absence of a plan leaves a fresh start as the way out.
  const resumePlan = status?.resume_plan ?? null;

  if (restartable) {
    return (
      <section className="production-panel">
        <h2>Production de l’article</h2>
        {status ? (
          <p className="production-counters">
            La production précédente s’est terminée en{" "}
            <strong>{STATUS_LABELS[status.status] ?? status.status}</strong>.
          </p>
        ) : null}
        <p>
          AutoWork collecte et archive les sources ; ChatGPT établit les
          références et analyse chaque source technique ; AutoWork normalise et
          valide les artefacts avant la synthèse.
        </p>
        {resumePlan ? (
          <p className="production-counters">
            Les artefacts déjà produits sont conservés. La reprise repart de
            l’étape{" "}
            <strong>
              {STAGE_LABELS[resumePlan.resume_from_stage] ??
                resumePlan.resume_from_stage}
            </strong>
            {resumePlan.reused_artifacts.length > 0
              ? ` et réutilise ${resumePlan.reused_artifacts
                  .map((stage) => STAGE_ARTIFACT_LABELS[stage] ?? stage)
                  .join(", ")}`
              : ""}
            {` (${resumePlan.model_calls_expected} appel(s) modèle au plus).`}
          </p>
        ) : null}
        {startMutation.error ? (
          <p className="error-message" role="alert">
            {sanitizeTextForDisplay(
              productionErrorMessage(
                startMutation.error,
                "La production n’a pas pu être démarrée.",
              ),
            )}
          </p>
        ) : null}
        {resumeMutation.error ? (
          <p className="error-message" role="alert">
            {sanitizeTextForDisplay(String(resumeMutation.error))}
          </p>
        ) : null}
        {resumePlan ? (
          <button
            className="button"
            disabled={resumeMutation.isPending}
            onClick={() => resumeMutation.mutate()}
          >
            {resumeMutation.isPending ? "Reprise…" : "Reprendre la production"}
          </button>
        ) : batchOwned ? (
          <p role="note">
            Cet article appartient à une production d’édition. Une nouvelle
            production isolée ne réparerait pas l’article du lot : reprenez-le
            depuis la revue de l’édition.
          </p>
        ) : (
          <button
            className="button"
            disabled={startMutation.isPending}
            onClick={() => {
              const idempotencyKey = startIdempotencyKey ?? crypto.randomUUID();
              setStartIdempotencyKey(idempotencyKey);
              startMutation.mutate(idempotencyKey);
            }}
          >
            {startMutation.isPending
              ? "Démarrage…"
              : status
                ? "Relancer la production"
                : "Produire cet article"}
          </button>
        )}
        <ProductionStateTransfer
          subjectId={subjectId}
          productionStatus={status ?? null}
        />
        <ProductionRunHistory runs={runs.data} isLoading={runs.isPending} />
      </section>
    );
  }

  const stageList = [...RETRYABLE_PRODUCTION_STAGES];
  // Warnings are recoveries the parser made: worth showing, never blocking.
  const warnings = status.warnings ?? [];

  // Tolerate a response without per-stage detail rather than crashing the page.
  const stages: Partial<Record<string, StageStatus>> = status.stages ?? {};
  const issueStage = stages[status.current_stage];
  const issueCode = status.error_code ?? issueStage?.error_code ?? null;
  const issueMessage =
    status.error_message ?? issueStage?.error_message ?? null;
  const showIssue =
    status.status === "needs_review" || status.status === "failed";
  const safeExtractionProgress = status.extraction_progress
    ? {
        ...status.extraction_progress,
        sources: status.extraction_progress.sources.map((source) => ({
          ...source,
          canonical_url: sanitizeUrlForDisplay(source.canonical_url),
        })),
      }
    : status.extraction_progress;
  const blockingSources = showIssue
    ? getBlockingSources(status.error_details, safeExtractionProgress)
    : [];
  const blockingRoutingSourceUrls = new Set(
    (routing?.sources ?? [])
      .filter(isBlockingRoutingSource)
      .map((source) => source.source_url),
  );
  const skippedSources = getSkippedSources(safeExtractionProgress);
  const currentSupplementalIssues = repairs.data?.supplemental_source_issues;
  const manualArchiveCollectionIds = new Map(
    (currentSupplementalIssues ?? [])
      .filter(
        (issue) =>
          issue.recommended_action === "archive_manual_content" &&
          issue.source_url &&
          issue.collection_id,
      )
      .map((issue) => [issue.source_url!, issue.collection_id!]),
  );
  const pendingReferenceIssues = (currentSupplementalIssues ?? []).filter(
    (issue) => issue.recommended_action === "rebuild_references",
  );
  const currentSupplementalUrls =
    currentSupplementalIssues && repairs.data?.has_more !== true
      ? new Set(
          currentSupplementalIssues.flatMap((issue) =>
            issue.source_url ? [issue.source_url] : [],
          ),
        )
      : null;
  const presentedWarnings = warnings
    .map((warning) => {
      const formatted = formatProductionWarning(
        warning,
        blockingRoutingSourceUrls,
      );
      return {
        ...formatted,
        archiveCollectionId:
          formatted.code === "supplemental_collection_failed" && formatted.url
            ? (manualArchiveCollectionIds.get(formatted.url) ?? null)
            : null,
      };
    })
    .filter(
      (warning) =>
        warning.code !== "supplemental_collection_failed" ||
        !warning.url ||
        currentSupplementalUrls === null ||
        currentSupplementalUrls.has(warning.url),
    )
    .map((warning) => ({
      ...warning,
      url: warning.url ? sanitizeUrlForDisplay(warning.url) : null,
      message: sanitizeTextForDisplay(warning.message),
    }))
    .concat(
      skippedSources.map((source) => ({
        code: "source_skip",
        title: "Source complémentaire omise de l’extraction",
        source: source.title,
        url: source.url,
        message:
          "Son archive n’a pas pu être analysée ; la production continue sans elle.",
        raw: "",
        archiveCollectionId: null,
      })),
    );
  const supplementalWarnings = presentedWarnings.filter(
    (warning) => warning.code === "supplemental_collection_failed",
  );
  const genericWarnings = groupGenericWarnings(
    presentedWarnings.filter(
      (warning) => warning.title === "Avertissement non bloquant",
    ),
  );
  const specificWarnings = presentedWarnings.filter(
    (warning) =>
      warning.code !== "supplemental_collection_failed" &&
      warning.title !== "Avertissement non bloquant",
  );
  const rejectedItems = orderedRejectedItems(status.extraction_rejections);
  const rejectedGroups = groupRejectedItems(rejectedItems);
  const rejectedRuleCount =
    status.extraction_rejections?.q2_rejected_rule_count ??
    rejectedItems.filter((entry) => entry.proposal_kind === "rule").length;
  const rejectedArtifactCount =
    status.extraction_rejections?.q2_rejected_artifact_count ??
    rejectedItems.filter((entry) => entry.proposal_kind !== "rule").length;
  const completedStages = stageList.filter(
    (stage) => stages[stage]?.status === "succeeded",
  ).length;
  const issueStageIndex = RETRYABLE_PRODUCTION_STAGES.indexOf(
    status.current_stage,
  );
  const reconciliationRequired =
    status.status === "needs_review" &&
    status.error_code === "model_submission_reconciliation_required" &&
    status.reconciliation !== null &&
    status.reconciliation !== undefined;
  const retryBlockedByErrorCode = RETRY_BLOCKED_ERROR_CODES.has(
    status.error_code ?? issueCode ?? "",
  );
  const synthesisCorrectionRetry = SYNTHESIS_CORRECTION_RETRY_ERROR_CODES.has(
    status.error_code ?? issueCode ?? "",
  );
  // An unresolved provider submission owns the only recovery gesture: the
  // backend refuses every retry until the exact answer is adopted, so no
  // generic retry control — current stage or earlier — is offered here.
  const retryStages: readonly RetryStage[] =
    reconciliationRequired || retryBlockedByErrorCode
      ? []
      : synthesisCorrectionRetry
        ? status.current_stage === "synthesis"
          ? ["synthesis"]
          : []
        : status.status === "ready"
          ? RETRYABLE_PRODUCTION_STAGES
          : showIssue && issueStageIndex >= 0
            ? RETRYABLE_PRODUCTION_STAGES.slice(0, issueStageIndex + 1)
            : [];
  const issueRetryStage = showIssue ? status.current_stage : null;
  const synthesisCorrectionRetryAvailable =
    synthesisCorrectionRetry && issueRetryStage === "synthesis";
  const currentStageRetryRecommended = status.recovery_disposition === "auto";

  return (
    <section className="production-panel">
      <div className="production-panel__heading">
        <div>
          <p className="eyebrow">Pipeline de production</p>
          <h2>{status.title}</h2>
        </div>
        <span className={`badge production-status is-${status.status}`}>
          {STATUS_LABELS[status.status] ?? status.status}
        </span>
      </div>

      <p className="production-counters">
        Progression : <strong>{completedStages}</strong> / {stageList.length}{" "}
        étapes
      </p>
      <progress max={stageList.length} value={completedStages}>
        {completedStages}/{stageList.length}
      </progress>

      {status.current_stage === "extraction" && safeExtractionProgress ? (
        <ExtractionProgressView progress={safeExtractionProgress} />
      ) : null}

      <ol className="production-stage-list">
        {stageList.map((stage, i) => (
          <ProductionStageCard
            key={stage}
            stage={stage}
            status={stages[stage]?.status || "pending"}
            stageNumber={i + 1}
            isActive={status.current_stage === stage}
            reused={stages[stage]?.reused}
            detail={stageDetail(stage, stages[stage])}
          />
        ))}
      </ol>

      <nav className="production-links" aria-label="Détail des étapes">
        <a href={`/subjects/${subjectId}#sources`}>Voir les sources</a>
        <a href={`/subjects/${subjectId}/production/artifacts/references`}>
          Voir les références
        </a>
        <a href={`/subjects/${subjectId}/production/artifacts/extraction`}>
          Voir l’extraction
        </a>
        <a
          href={`/subjects/${subjectId}/production/artifacts/relevance_projection`}
        >
          Voir le périmètre des preuves
        </a>
        <a href={`/subjects/${subjectId}/production/artifacts/synthesis`}>
          Voir la synthèse
        </a>
        {status.status === "ready" ? (
          <>
            <a href={`/subjects/${subjectId}/production/artifacts/publication`}>
              Aperçu
            </a>
            <Link to={`/subjects/${subjectId}/editor`}>
              Ouvrir l’atelier éditorial
            </Link>
          </>
        ) : null}
      </nav>

      {showIssue && (
        <div className="error-message" role="alert">
          <h3>Problème bloquant</h3>
          <p>
            <strong>
              {STAGE_LABELS[status.current_stage] ?? status.current_stage}
            </strong>
            {" — "}
            {issueCopy(status.status, issueCode, blockingSources.length)}
          </p>
          <details>
            <summary>Détail diagnostic</summary>
            {blockingSources.length > 0 ? (
              <ul aria-label="Sources responsables">
                {blockingSources.map((source) => {
                  const displayUrl = source.url
                    ? sanitizeUrlForDisplay(source.url)
                    : null;
                  const href = source.url ? safeHttpHref(source.url) : null;
                  return (
                    <li key={source.sourceId}>
                      {source.title ? (
                        <strong>{sanitizeTextForDisplay(source.title)}</strong>
                      ) : null}
                      {displayUrl ? (
                        <>
                          {source.title ? <br /> : null}
                          {href ? (
                            <a href={href}>{displayUrl}</a>
                          ) : (
                            <span>{displayUrl}</span>
                          )}
                        </>
                      ) : (
                        <strong>{source.sourceId}</strong>
                      )}
                      {source.errorCode ? (
                        <>
                          <br />
                          <code>{source.errorCode}</code>
                        </>
                      ) : null}
                    </li>
                  );
                })}
              </ul>
            ) : null}
            <p>Code : {issueCode ?? "inconnu"}</p>
            {issueMessage ? (
              <p>{sanitizeTextForDisplay(issueMessage)}</p>
            ) : null}
          </details>
          <a href={stageArtifactHref(subjectId, status.current_stage)}>
            Voir les détails de l’étape
          </a>
          {routing?.status === "needs_review" &&
          issueCode === "publication_routing_needs_review" ? (
            <>
              {" · "}
              <a href="#production-routing-card">Corriger les sources ↓</a>
            </>
          ) : null}
        </div>
      )}

      {routing?.status === "needs_review" ? (
        <ProductionRoutingDetails
          routing={routing}
          subjectId={subjectId}
          productionRunId={routingRunId}
        />
      ) : null}

      {status.status === "needs_review" &&
      status.error_code === "model_submission_reconciliation_required" &&
      !reconciliationRequired ? (
        <p role="note">
          Les données de réconciliation ne sont pas disponibles : ne relancez
          pas l’étape. Actualisez la page, ou ouvrez la revue technique de
          l’édition pour retrouver la soumission.
        </p>
      ) : null}
      {reconciliationRequired && status.reconciliation ? (
        <ReconciliationPanel
          runId={status.run_id}
          reconciliation={status.reconciliation}
          onRecovered={() => void refetch()}
        />
      ) : null}

      {!reconciliationRequired &&
        showIssue &&
        issueRetryStage &&
        retryStages.includes(issueRetryStage) && (
          <div className="production-retry-primary">
            <p>
              <strong>Relancer depuis {STAGE_LABELS[issueRetryStage]}</strong>
              <br />
              {RETRY_DESCRIPTIONS[issueRetryStage]}
            </p>
            {!currentStageRetryRecommended && (
              // Une disposition `manual_only` signifie que la reprise
              // automatique ne réglerait rien par elle-même — un contrôle
              // déterministe échoue à l'identique. Elle ne doit pas pour
              // autant priver l'analyste de la seule relance utile après un
              // correctif de code ou une correction de données.
              <p className="production-retry-primary__caveat">
                Cette étape a échoué sur un contrôle déterministe : la relance
                ne changera rien si la cause n’a pas été corrigée entre-temps.
              </p>
            )}
            {synthesisCorrectionRetryAvailable ? (
              <p className="production-retry-primary__caveat" role="note">
                Une relance ouvre une nouvelle génération et peut déclencher un
                nouvel appel modèle facturable.
              </p>
            ) : null}
            <button
              className="button"
              onClick={() => retryStageMutation.mutate(issueRetryStage)}
              disabled={retryStageMutation.isPending}
            >
              {retryStageMutation.isPending
                ? "Relance…"
                : "Relancer cette étape"}
            </button>
          </div>
        )}

      {retryStageMutation.error ? (
        <p className="error-message" role="alert">
          La relance n’a pas pu démarrer :{" "}
          {sanitizeTextForDisplay(String(retryStageMutation.error))}
        </p>
      ) : null}

      <div className="production-actions">
        {!reconciliationRequired && status.status === "ready" && (
          <label>
            Relancer depuis…
            <select
              aria-label="Relancer depuis une étape"
              defaultValue=""
              onChange={(event) => {
                const stage = event.target.value as RetryStage;
                if (stage) retryStageMutation.mutate(stage);
              }}
              disabled={retryStageMutation.isPending}
            >
              <option value="">Choisir une étape</option>
              {retryStages.map((stage) => (
                <option key={stage} value={stage}>
                  {STAGE_LABELS[stage]}
                </option>
              ))}
            </select>
          </label>
        )}
        {!reconciliationRequired && showIssue && retryStages.length > 1 && (
          <details>
            <summary>Relancer depuis une étape précédente</summary>
            <div>
              {retryStages
                .filter(
                  (stage) =>
                    stage !== issueRetryStage ||
                    !retryStages.includes(issueRetryStage),
                )
                .map((stage) => (
                  <button
                    key={stage}
                    className="button button--secondary"
                    onClick={() => retryStageMutation.mutate(stage)}
                    disabled={retryStageMutation.isPending}
                  >
                    Relancer depuis {STAGE_LABELS[stage]}
                  </button>
                ))}
            </div>
          </details>
        )}

        {status.status === "running" && (
          <button
            className="button button--danger"
            onClick={() => cancelMutation.mutate(status.run_id)}
            disabled={cancelMutation.isPending}
          >
            {cancelMutation.isPending ? "Annulation…" : "Annuler"}
          </button>
        )}

        {onClose && (
          <button className="button button--secondary" onClick={onClose}>
            Fermer
          </button>
        )}
      </div>

      <ProductionStateTransfer
        subjectId={subjectId}
        productionStatus={status}
      />

      <ProductionRunHistory runs={runs.data} isLoading={runs.isPending} />

      {(presentedWarnings.length > 0 ||
        (status.status !== "needs_review" &&
          pendingReferenceIssues.length > 0)) && (
        <section
          className="verification-warning"
          role="note"
          aria-labelledby="production-warnings-heading"
        >
          <details
            open={
              presentedWarnings.length <= 5 ||
              (status.status !== "needs_review" &&
                pendingReferenceIssues.length > 0) ||
              presentedWarnings.some((warning) => warning.archiveCollectionId)
            }
          >
            <summary id="production-warnings-heading">
              Avertissements non bloquants ({presentedWarnings.length})
            </summary>
            {status.status !== "needs_review" &&
            pendingReferenceIssues.length > 0 ? (
              <div className="production-reference-rebuild" role="note">
                <p>
                  {pendingReferenceIssues.length} source(s) archivée(s) en
                  attente d’intégration.
                </p>
                {confirmReferenceRebuild ? (
                  <div>
                    <p>
                      La production sera relancée depuis l’extraction : la
                      synthèse et l’enrichissement seront régénérés (appels au
                      modèle). Continuer ?
                    </p>
                    <button
                      type="button"
                      className="button"
                      disabled={referenceRebuildMutation.isPending}
                      onClick={() => referenceRebuildMutation.mutate()}
                    >
                      {referenceRebuildMutation.isPending
                        ? "Relance…"
                        : "Relancer"}
                    </button>
                    <button
                      type="button"
                      className="button button--secondary"
                      disabled={referenceRebuildMutation.isPending}
                      onClick={() => setConfirmReferenceRebuild(false)}
                    >
                      Annuler
                    </button>
                  </div>
                ) : (
                  <button
                    type="button"
                    className="button button--secondary"
                    onClick={() => {
                      setReferenceRebuildMessage(null);
                      if (status.status === "ready") {
                        setConfirmReferenceRebuild(true);
                      } else {
                        referenceRebuildMutation.mutate();
                      }
                    }}
                    disabled={referenceRebuildMutation.isPending}
                  >
                    {referenceRebuildMutation.isPending
                      ? "Intégration…"
                      : "Intégrer les sources archivées"}
                  </button>
                )}
                {referenceRebuildMessage ? (
                  <p role="status">{referenceRebuildMessage}</p>
                ) : null}
                {referenceRebuildMutation.error ? (
                  <p className="error-message" role="alert">
                    {referenceRebuildMutation.error instanceof ApiError
                      ? `${referenceRebuildMutation.error.message} (${referenceRebuildMutation.error.code})`
                      : sanitizeTextForDisplay(
                          String(referenceRebuildMutation.error),
                        )}
                  </p>
                ) : null}
              </div>
            ) : null}
            <ul>
              {[...supplementalWarnings, ...specificWarnings].map(
                (warning, index) => {
                  const href = warning.url ? safeHttpHref(warning.url) : null;
                  return (
                    <li
                      key={`${warning.code}-${warning.source ?? ""}-${index}`}
                    >
                      <strong>{warning.title}</strong>
                      {warning.source ? (
                        <>
                          <br />
                          {href ? (
                            <a href={href}>
                              {sanitizeTextForDisplay(warning.source)}
                            </a>
                          ) : (
                            <span>
                              {sanitizeTextForDisplay(warning.source)}
                            </span>
                          )}
                        </>
                      ) : null}
                      <br />
                      <span>{warning.message}</span>
                      {warning.archiveCollectionId ? (
                        <>
                          <br />
                          <UnarchivedSourceContentAction
                            subjectId={subjectId}
                            collectionId={warning.archiveCollectionId}
                          />
                        </>
                      ) : null}
                    </li>
                  );
                },
              )}
              {genericWarnings.map(({ message, warnings }, index) => (
                <li key={`generic-warning-${index}`}>
                  <strong>
                    {message} × {warnings.length}
                  </strong>
                  {warnings.some((warning) => warning.source) ? (
                    <ul>
                      {warnings.map((warning, sourceIndex) => {
                        if (!warning.source) return null;
                        const href = warning.url
                          ? safeHttpHref(warning.url)
                          : null;
                        return (
                          <li key={`${warning.source}-${sourceIndex}`}>
                            {href ? (
                              <a href={href}>
                                {sanitizeTextForDisplay(warning.source)}
                              </a>
                            ) : (
                              <span>
                                {sanitizeTextForDisplay(warning.source)}
                              </span>
                            )}
                          </li>
                        );
                      })}
                    </ul>
                  ) : null}
                </li>
              ))}
            </ul>
          </details>
        </section>
      )}

      {rejectedGroups.length > 0 && (
        <section
          aria-labelledby="production-rejections-heading"
          className="production-rejections"
        >
          <h3 id="production-rejections-heading">
            Éléments écartés de la publication
          </h3>
          <p>
            {rejectedRuleCount} règle(s) de détection et {rejectedArtifactCount}{" "}
            artefact(s) écarté(s).
          </p>
          <table aria-label="Éléments écartés de la publication">
            <thead>
              <tr>
                <th scope="col">Source</th>
                <th scope="col">Type</th>
                <th scope="col">Valeur</th>
                <th scope="col">Raison</th>
              </tr>
            </thead>
            {rejectedGroups.map(([sourceId, entries]) => (
              <tbody key={sourceId}>
                <tr>
                  <th colSpan={4} scope="rowgroup">
                    Source {sourceId}
                  </th>
                </tr>
                {entries.map((entry, index) => {
                  const isRule = entry.proposal_kind === "rule";
                  return (
                    <tr
                      className={isRule ? "verification-warning" : undefined}
                      key={`${sourceId}-${entry.proposal_index}-${index}`}
                    >
                      <td>{sourceId}</td>
                      <td>
                        {isRule ? (
                          <strong>
                            Règle de détection — non publiée
                            {entry.artifact_type
                              ? ` (${entry.artifact_type})`
                              : ""}
                          </strong>
                        ) : (
                          (entry.artifact_type ?? "inconnu")
                        )}
                      </td>
                      <td>
                        <code>{entry.value || "Valeur non conservée"}</code>
                      </td>
                      <td>{entry.reason_code || "raison inconnue"}</td>
                    </tr>
                  );
                })}
              </tbody>
            ))}
          </table>
        </section>
      )}

      <details className="production-diagnostics">
        <summary>Diagnostic</summary>
        <div className="production-meta">
          <p>Identifiant du run : {status.run_id}</p>
          <p>Créé : {new Date(status.created_at).toLocaleString()}</p>
          {status.started_at && (
            <p>Démarré : {new Date(status.started_at).toLocaleString()}</p>
          )}
          {status.finished_at && (
            <p>Terminé : {new Date(status.finished_at).toLocaleString()}</p>
          )}
          <p>Tentative pipeline : {status.pipeline_generation}</p>
          {warnings.length > 0 ? (
            <div>
              <p>Avertissements bruts</p>
              <ul>
                {warnings.map((warning, index) => (
                  <li key={`${warning}-${index}`}>
                    <code>{sanitizeUrlForDisplay(warning)}</code>
                  </li>
                ))}
              </ul>
            </div>
          ) : null}
          {status.error_details ? (
            <pre>
              {JSON.stringify(
                safeDiagnosticValue(status.error_details),
                null,
                2,
              )}
            </pre>
          ) : null}
          {stageList
            .filter((stage) => stages[stage]?.reused)
            .map((stage) => {
              const entry = stages[stage];
              return (
                <p key={stage}>
                  {STAGE_LABELS[stage]} : réutilisée depuis un calcul précédent
                  {entry?.reused_from_artifact_id
                    ? ` (${entry.reused_from_artifact_id})`
                    : ""}
                  {entry?.reused_from_created_at
                    ? ` · calcul original : ${new Date(entry.reused_from_created_at).toLocaleString()}`
                    : ""}
                  {entry?.research_date
                    ? ` · research_date : ${entry.research_date}`
                    : ""}
                </p>
              );
            })}
        </div>
      </details>
    </section>
  );
}
