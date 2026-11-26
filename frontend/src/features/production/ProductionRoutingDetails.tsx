import { useRef, useState, type FormEvent } from "react";
import { useQuery, useQueryClient } from "@tanstack/react-query";

import { ApiError } from "../../api/editions";
import type {
  ProductionRoutingProjection,
  ProductionRoutingSource,
} from "../../api/production";
import {
  getSubjectProductionRepairs,
  rebuildSubjectReferences,
  useDecideSubjectProductionRepair,
  useRedecideSubjectProductionRouting,
} from "../../api/production";
import { safeHttpHref, sanitizeUrlForDisplay } from "../../urlDisplay";
import { RoutingSourceAdditionForm } from "./RoutingSourceAdditionForm";

function formatLabel(routing: ProductionRoutingProjection | undefined): string {
  if (!routing || routing.status === "not_yet") return "à déterminer";
  if (routing.status === "needs_review") return "Qualification à revoir";
  if (routing.publication_kind === "article") return "Article";
  if (routing.publication_kind === "brief") return "Brève";
  return "à déterminer";
}

function extractionLabel(
  state: ProductionRoutingProjection["extraction_verification_state"],
): string {
  switch (state) {
    case "verified":
      return "Vérifiée";
    case "needs_review":
      return "À vérifier";
    case "stale":
      return "Obsolète";
    case "not_yet":
      return "Pas encore disponible";
  }
}

function sourceLink(sourceUrl: string): {
  href: string | null;
  label: string;
} {
  const href = safeHttpHref(sourceUrl);
  const displayUrl = sanitizeUrlForDisplay(sourceUrl);
  if (!href) return { href: null, label: displayUrl };
  try {
    const url = new URL(href);
    return { href, label: `${url.host}${url.pathname}${url.search}` };
  } catch {
    return {
      href,
      label: displayUrl.replace(/^https?:\/\//i, ""),
    };
  }
}

function collectionStateLabel(state: string | null | undefined): string | null {
  switch (state) {
    case "blocked":
      return "bloquée";
    case "unavailable":
      return "indisponible";
    case "failed_retryable":
      return "en échec, réessayable";
    case "failed_terminal":
      return "en échec définitif";
    case "archived":
      return "archivée";
    case "completed":
    case "succeeded":
      return "collectée";
    case null:
    case undefined:
      return null;
    default:
      return "à vérifier";
  }
}

function responseStatusCode(source: ProductionRoutingSource): string | null {
  const diagnostic = `${source.error_code ?? ""} ${source.failure_code}`;
  return diagnostic.match(/(?:^|\D)(401|403)(?:\D|$)/)?.[1] ?? null;
}

function sourceStateForReason(
  reasonCode: string | null,
  source: ProductionRoutingSource,
): string {
  const collectionState = collectionStateLabel(source.collection_state);
  const sourceDiagnostic =
    `${source.error_code ?? ""} ${source.failure_code}`.toLowerCase();
  if (
    /non_document|not_document|response_page|not_html|non_html/.test(
      sourceDiagnostic,
    )
  ) {
    return collectionState
      ? `${collectionState}; page de réponse non documentaire`
      : "page de réponse non documentaire";
  }
  if (/unreadable/.test(sourceDiagnostic)) {
    return collectionState === "archivée"
      ? "archivée mais illisible"
      : collectionState
        ? `${collectionState}; contenu illisible`
        : "contenu illisible";
  }
  switch (reasonCode) {
    case "critical_source_inaccessible": {
      const statusCode = responseStatusCode(source);
      if (statusCode) return `bloquée (HTTP ${statusCode})`;
      return collectionState
        ? `inaccessible, collecte ${collectionState}`
        : "inaccessible";
    }
    case "critical_source_unreadable":
      return collectionState === "archivée"
        ? "archivée mais illisible"
        : collectionState
          ? `${collectionState}; contenu illisible`
          : "contenu illisible";
    case "critical_source_alternative_provenance":
      return collectionState
        ? `${collectionState}; provenance alternative à vérifier`
        : "provenance alternative à vérifier";
    case "brief_evidence_chronology_missing":
      return collectionState
        ? `${collectionState}, sans date vérifiée`
        : "aucune date vérifiée";
    default:
      return collectionState ?? "état de collecte à vérifier";
  }
}

function sourceRoleAndTier(source: ProductionRoutingSource): string {
  const tier = source.tier ? source.tier.toUpperCase() : "non renseigné";
  const role = source.editorial_role
    ? source.editorial_role.toUpperCase()
    : "non renseigné";
  return `Niveau ${tier} · rôle éditorial ${role}`;
}

function isBlockingSource(source: ProductionRoutingSource): boolean {
  if (source.remaining_control_code === "no_routing_block") return false;
  if (source.remaining_control_code === "human_review_required") return true;
  return source.criticality === "critical";
}

function warningSourceState(source: ProductionRoutingSource): string {
  const diagnostic =
    `${source.error_code ?? ""} ${source.failure_code}`.toLowerCase();
  const collectionState = collectionStateLabel(source.collection_state);
  if (
    /non_document|not_document|response_page|not_html|non_html/.test(diagnostic)
  ) {
    return collectionState
      ? `${collectionState}; page de réponse non documentaire`
      : "page de réponse non documentaire";
  }
  if (/unreadable/.test(diagnostic)) {
    return collectionState === "archivée"
      ? "archivée mais illisible"
      : collectionState
        ? `${collectionState}; contenu illisible`
        : "contenu illisible";
  }
  return collectionState ?? "état de collecte à vérifier";
}

function reviewCause(reasonCode: string | null): string {
  switch (reasonCode) {
    case "critical_source_inaccessible":
      return "Une source critique est inaccessible.";
    case "critical_source_unreadable":
      return "Une source critique ne peut pas être lue.";
    case "critical_source_alternative_provenance":
      return "La provenance alternative d’une source critique doit être vérifiée.";
    case "brief_evidence_chronology_missing":
      return "La chronologie de la brève ne peut pas être établie à partir des événements extraits.";
    case "critical_source_missing":
      return "Source critique manquante ou non lisible (décision antérieure).";
    case "provenance_mismatch":
      return "La lignée de l’artefact ne correspond pas à celle de l’instantané.";
    case "incomplete_extraction":
      return "Une source d’extraction a été omise ou a échoué sans diagnostic critique.";
    case "missing_extraction_artifact":
      return "L’artefact de l’étape Extraction est manquant.";
    case "invalid_extraction_artifact":
      return "L’artefact de l’étape Extraction est invalide ou obsolète.";
    case "missing_relevance_artifact":
      return "L’artefact de l’étape Périmètre des preuves est manquant.";
    case "invalid_relevance_artifact":
      return "L’artefact de l’étape Périmètre des preuves est invalide ou obsolète.";
    case "incomplete_projection":
      return "L’artefact de l’étape Périmètre des preuves est incomplet ou obsolète.";
    default:
      return "Le routage nécessite une vérification.";
  }
}

function actionForReason(reasonCode: string | null): string {
  switch (reasonCode) {
    case "critical_source_inaccessible":
    case "critical_source_unreadable":
      return "Dans l’onglet Pipeline, étape Sources : réacquérir ou remplacer la source.";
    case "critical_source_alternative_provenance":
      return "Dans l’onglet Revue, section Revue technique : examiner le justificatif ou la preuve d’acquisition.";
    case "brief_evidence_chronology_missing":
      return "Dans l’onglet Pipeline, étape Sources : une acquisition datée est nécessaire pour les sources CORE/PRIMARY listées.";
    case "critical_source_missing":
      return "Dans l’onglet Pipeline, étape Sources, vérifiez les archives et réacquérez la source si nécessaire.";
    case "provenance_mismatch":
      return "Dans l’onglet Pipeline, relancez Extraction puis Périmètre des preuves ; rien n’a été publié.";
    case "incomplete_extraction":
    case "missing_extraction_artifact":
    case "invalid_extraction_artifact":
      return "Relancez l’étape Extraction dans l’onglet Pipeline ; rien n’a été publié.";
    case "missing_relevance_artifact":
    case "invalid_relevance_artifact":
    case "incomplete_projection":
      return "Relancez l’étape Périmètre des preuves dans l’onglet Pipeline ; rien n’a été publié.";
    default:
      return "Ouvrez l’onglet Pipeline pour examiner ce motif avant de poursuivre.";
  }
}

function apiErrorMessage(error: unknown): string {
  if (error instanceof ApiError) {
    const message = error.details?.message;
    const code = error.details?.code;
    const value =
      typeof message === "string"
        ? message
        : typeof code === "string"
          ? code
          : error.message;
    return value.replace(/\p{Cc}/gu, " ").slice(0, 400);
  }
  return error instanceof Error
    ? error.message.replace(/\p{Cc}/gu, " ").slice(0, 400)
    : "La production n’a pas pu être effectuée.";
}

function RebuildSubjectReferencesAction({ subjectId }: { subjectId: string }) {
  const queryClient = useQueryClient();
  const [status, setStatus] = useState<string | null>(null);
  const [pending, setPending] = useState(false);

  async function rebuild() {
    setPending(true);
    setStatus(null);
    try {
      const result = await rebuildSubjectReferences(subjectId, {
        resume: true,
      });
      await Promise.all([
        queryClient.invalidateQueries({ queryKey: ["production", subjectId] }),
        queryClient.invalidateQueries({
          queryKey: ["production-repairs", subjectId],
        }),
      ]);
      setStatus(
        result.resume_error
          ? "Références reconstruites, mais la reprise a échoué : relancez la production."
          : "Références reconstruites ; la production reprend à l’extraction.",
      );
    } catch (error) {
      setStatus(apiErrorMessage(error));
    } finally {
      setPending(false);
    }
  }

  return (
    <>
      <button
        type="button"
        className="button"
        disabled={pending}
        onClick={() => void rebuild()}
      >
        {pending
          ? "Reconstruction…"
          : "Reconstruire les références et reprendre"}
      </button>
      {status ? <p role="status">{status}</p> : null}
    </>
  );
}

type RoutingRepairIssue = {
  repair_key: string;
  collection_id?: string | null;
  repair_state?: string;
  recommended_action?: string;
  source_url?: string | null;
  kind?: string;
  content_replaceable?: boolean;
  rebuild_required?: boolean;
  resolved?: boolean;
};

function sourceStatusWithUnreadableHint(
  status: string,
  source: ProductionRoutingSource,
): string {
  const diagnostic = `${source.error_code ?? ""} ${source.failure_code}`;
  if (
    !/unreadable/i.test(diagnostic) ||
    /illisible|texte illisible/i.test(status)
  ) {
    return status;
  }
  return `${status} (texte illisible)`;
}

function requiresReferenceRebuild(issue: RoutingRepairIssue): boolean {
  return (
    issue.recommended_action === "rebuild_references" ||
    (issue.rebuild_required === true && issue.resolved === false)
  );
}

function PendingReferenceRebuildNotice({
  subjectId,
  issues,
}: {
  subjectId: string;
  issues: RoutingRepairIssue[];
}) {
  return (
    <aside
      className="production-routing__review"
      role="status"
      style={{
        padding: "0.75rem 1rem",
        border: "1px solid #c98035",
        borderRadius: "0.65rem",
        background: "#fff8eb",
      }}
    >
      <p>
        Du contenu a été archivé pour {issues.length} source
        {issues.length > 1 ? "s" : ""} : reconstruisez les références pour
        l’intégrer, puis la production reprendra.
      </p>
      <ul>
        {issues.map((issue) => {
          const link = sourceLink(issue.source_url ?? "");
          return (
            <li key={issue.repair_key}>
              {link.href ? (
                <a href={link.href} rel="noreferrer" target="_blank">
                  {link.label}
                </a>
              ) : (
                link.label
              )}
            </li>
          );
        })}
      </ul>
      <RebuildSubjectReferencesAction subjectId={subjectId} />
    </aside>
  );
}

function ProductionRoutingSourceList({
  subjectId,
  ...props
}: {
  sources: ProductionRoutingSource[];
  reasonCode: string | null;
  subjectId?: string;
  productionRunId?: string;
  redecidePending?: boolean;
  onWaiverSuccess?: () => Promise<string>;
  onRowFormOpen?: () => void;
  warning?: boolean;
  repairIssues?: RoutingRepairIssue[];
  pendingReferenceUrls?: Set<string>;
}) {
  return (
    <ProductionRoutingSourceListContent {...props} subjectId={subjectId} />
  );
}

function ProductionRoutingSourceListContent({
  sources,
  reasonCode,
  subjectId,
  productionRunId,
  redecidePending = false,
  onWaiverSuccess,
  onRowFormOpen,
  warning = false,
  repairIssues,
  pendingReferenceUrls,
}: {
  sources: ProductionRoutingSource[];
  reasonCode: string | null;
  subjectId?: string;
  productionRunId?: string;
  redecidePending?: boolean;
  onWaiverSuccess?: () => Promise<string>;
  onRowFormOpen?: () => void;
  warning?: boolean;
  repairIssues?: RoutingRepairIssue[];
  pendingReferenceUrls?: Set<string>;
}) {
  const [openAddition, setOpenAddition] = useState<{
    sourceKey: string;
    mode: "content" | "replacement";
  } | null>(null);
  const [openWaiver, setOpenWaiver] = useState<string | null>(null);

  return (
    <ul>
      {sources.map((source, index) => {
        const link = sourceLink(source.source_url);
        const sourceKey = `${source.source_id ?? link.href ?? link.label}-${index}`;
        const sourceTier = source.tier.toLowerCase();
        const initialTier =
          sourceTier === "supporting" || sourceTier === "technical"
            ? sourceTier
            : "core";
        const sourceRole = source.editorial_role?.toLowerCase();
        const initialEditorialRole =
          sourceRole === "corroboration" ||
          sourceRole === "context" ||
          sourceRole === "counter_analysis"
            ? sourceRole
            : "primary";
        const additionMode =
          openAddition?.sourceKey === sourceKey ? openAddition.mode : null;
        const repairIssue = source.repair_key
          ? repairIssues?.find(
              (issue) => issue.repair_key === source.repair_key,
            )
          : undefined;
        const q2RepairIssue = source.repair_key
          ? repairIssues?.find(
              (issue) =>
                issue.repair_key === source.repair_key &&
                issue.kind === "source_extraction_failed",
            )
          : undefined;
        const contentCollectionId = q2RepairIssue
          ? q2RepairIssue.content_replaceable === true
            ? q2RepairIssue.collection_id
            : undefined
          : repairIssue?.collection_id;
        const referenceRebuildPending = pendingReferenceUrls?.has(
          source.source_url,
        );
        return (
          <li key={sourceKey}>
            {link.href ? (
              <a href={link.href} rel="noreferrer" target="_blank">
                {link.label}
              </a>
            ) : (
              link.label
            )}
            {" · "}
            {sourceRoleAndTier(source)}
            {" · collecte "}
            {sourceStatusWithUnreadableHint(
              warning
                ? warningSourceState(source)
                : sourceStateForReason(reasonCode, source),
              source,
            )}
            {!warning ? (
              <>
                {subjectId ? (
                  additionMode ? null : (
                    <div className="production-routing__source-actions">
                      {openWaiver === sourceKey ? (
                        <ProductionRoutingRepairAction
                          source={source}
                          subjectId={subjectId}
                          redecidePending={redecidePending}
                          onWaiverSuccess={onWaiverSuccess}
                          isOpen
                          onOpenChange={(isOpen) => {
                            if (!isOpen) setOpenWaiver(null);
                          }}
                        />
                      ) : (
                        <>
                          <ProductionRoutingRepairAction
                            source={source}
                            subjectId={subjectId}
                            pendingReferenceRebuild={referenceRebuildPending}
                            redecidePending={redecidePending}
                            onWaiverSuccess={onWaiverSuccess}
                            isOpen={false}
                            onOpenChange={(isOpen) => {
                              if (isOpen) {
                                onRowFormOpen?.();
                                setOpenAddition(null);
                                setOpenWaiver(sourceKey);
                              }
                            }}
                          />
                          {referenceRebuildPending ? null : repairIssue?.recommended_action ===
                            "rebuild_references" ? (
                            <>
                              <p>
                                Le contenu de cette page est archivé ; il reste
                                à reconstruire les références.
                              </p>
                              <RebuildSubjectReferencesAction
                                subjectId={subjectId}
                              />
                            </>
                          ) : (
                            <>
                              <button
                                type="button"
                                className="button button--secondary"
                                disabled={!contentCollectionId}
                                onClick={() => {
                                  onRowFormOpen?.();
                                  setOpenWaiver(null);
                                  setOpenAddition({
                                    sourceKey,
                                    mode: "content",
                                  });
                                }}
                              >
                                Fournir le contenu de cette page
                              </button>
                              {q2RepairIssue?.content_replaceable === false ? (
                                <p
                                  style={{
                                    color: "var(--text-muted, #596579)",
                                  }}
                                >
                                  Remplacement non autorisé pour cette source.
                                </p>
                              ) : null}
                            </>
                          )}
                          <button
                            type="button"
                            className="button button--secondary"
                            onClick={() => {
                              onRowFormOpen?.();
                              setOpenWaiver(null);
                              setOpenAddition({
                                sourceKey,
                                mode: "replacement",
                              });
                            }}
                          >
                            Remplacer par une autre source
                          </button>
                        </>
                      )}
                    </div>
                  )
                ) : (
                  <ProductionRoutingRepairAction
                    source={source}
                    redecidePending={redecidePending}
                    onWaiverSuccess={onWaiverSuccess}
                  />
                )}
                {additionMode ? (
                  <RoutingSourceAdditionForm
                    key={`${sourceKey}-${additionMode}`}
                    subjectId={subjectId}
                    productionRunId={productionRunId}
                    initialUrl={
                      additionMode === "content" ? source.source_url : ""
                    }
                    initialTier={
                      additionMode === "content" ? initialTier : "core"
                    }
                    initialEditorialRole={
                      additionMode === "content"
                        ? initialEditorialRole
                        : "primary"
                    }
                    requireManualFile={additionMode === "content"}
                    collectionId={contentCollectionId ?? undefined}
                    unreadableArchivedContent={
                      q2RepairIssue?.content_replaceable === true
                    }
                    mode={additionMode}
                    onCancel={() => setOpenAddition(null)}
                  />
                ) : null}
              </>
            ) : null}
          </li>
        );
      })}
    </ul>
  );
}

const waiverUnavailableMessages: Record<
  NonNullable<ProductionRoutingSource["waiver_unavailable_reason"]>,
  string
> = {
  no_current_repair_issue:
    "Aucune décision possible : la source n’a pas de problème de réparation courant.",
  repair_issue_stale: "Diagnostic périmé : relancez le routage.",
  repair_issue_identity_mismatch:
    "Identité de la source incohérente : relancez le routage.",
};

function ProductionRoutingRepairAction({
  source,
  subjectId,
  pendingReferenceRebuild = false,
  redecidePending,
  onWaiverSuccess,
  isOpen = false,
  onOpenChange = () => undefined,
}: {
  source: ProductionRoutingSource;
  subjectId?: string;
  pendingReferenceRebuild?: boolean;
  redecidePending: boolean;
  onWaiverSuccess?: () => Promise<string>;
  isOpen?: boolean;
  onOpenChange?: (isOpen: boolean) => void;
}) {
  if (source.criticality !== "critical") return null;

  const unavailableReason = source.waiver_unavailable_reason;
  if (unavailableReason) {
    return (
      <p style={{ color: "var(--text-muted, #596579)" }}>
        {pendingReferenceRebuild
          ? "Contenu archivé — en attente de reconstruction des références."
          : waiverUnavailableMessages[unavailableReason]}
      </p>
    );
  }

  if (
    source.human_waiver_path === "consumed_by_routing" ||
    source.repair_decision_id
  ) {
    return (
      <p>
        {`Écartée par ${source.repair_decision_actor_id ?? "un utilisateur"} : ${source.repair_decision_reason ?? "motif non renseigné"}`}
      </p>
    );
  }

  if (
    !subjectId ||
    !source.repair_key ||
    !source.observed_artifact_id ||
    source.observed_pipeline_generation === null ||
    source.observed_pipeline_generation === undefined
  ) {
    return null;
  }

  return (
    <ProductionRoutingRepairForm
      source={source}
      subjectId={subjectId}
      redecidePending={redecidePending}
      onWaiverSuccess={onWaiverSuccess}
      isOpen={isOpen}
      onOpenChange={onOpenChange}
    />
  );
}

function ProductionRoutingRepairForm({
  source,
  subjectId,
  redecidePending,
  onWaiverSuccess,
  isOpen,
  onOpenChange,
}: {
  source: ProductionRoutingSource;
  subjectId: string;
  redecidePending: boolean;
  onWaiverSuccess?: () => Promise<string>;
  isOpen: boolean;
  onOpenChange: (isOpen: boolean) => void;
}) {
  const [reason, setReason] = useState("");
  const [reasonError, setReasonError] = useState(false);
  const [successMessage, setSuccessMessage] = useState<string | null>(null);
  const reasonInput = useRef<HTMLTextAreaElement>(null);
  const repair = useDecideSubjectProductionRepair(
    subjectId,
    source.repair_key!,
  );

  function submit(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    const trimmedReason = reason.trim();
    if (!trimmedReason) {
      setReasonError(true);
      reasonInput.current?.focus();
      return;
    }
    setReasonError(false);
    repair.mutate(
      {
        action: "continue_without_source",
        observed_artifact_id: source.observed_artifact_id!,
        observed_pipeline_generation: source.observed_pipeline_generation!,
        expected_effective_decision_id:
          source.expected_effective_decision_id ?? null,
        reason: trimmedReason,
      },
      {
        onSuccess: () => {
          onOpenChange(false);
          if (onWaiverSuccess) {
            setSuccessMessage("Relance du routage en cours.");
            void onWaiverSuccess().then(setSuccessMessage);
          } else {
            setSuccessMessage("Décision enregistrée.");
          }
        },
      },
    );
  }

  if (repair.isSuccess) {
    return <p>{successMessage ?? "Décision enregistrée."}</p>;
  }

  const errorMessage = repair.error ? apiErrorMessage(repair.error) : null;

  return (
    <div>
      {!isOpen ? (
        <button
          type="button"
          className="button button--secondary"
          disabled={redecidePending}
          onClick={() => onOpenChange(true)}
        >
          Écarter cette source du routage
        </button>
      ) : (
        <form onSubmit={submit}>
          <label>
            Motif (obligatoire)
            <textarea
              ref={reasonInput}
              maxLength={500}
              value={reason}
              onChange={(event) => setReason(event.currentTarget.value)}
              aria-invalid={reasonError}
              aria-describedby="repair-reason-help"
            />
          </label>
          <p id="repair-reason-help">
            Pourquoi l’article peut-il être publié sans cette source ? Ce motif
            est conservé dans l’historique.
          </p>
          {reasonError ? (
            <p id="repair-reason-error" role="alert">
              Indiquez pourquoi l’article peut être publié sans cette source.
            </p>
          ) : null}
          <button
            type="submit"
            className="button"
            disabled={repair.isPending || redecidePending}
          >
            Confirmer
          </button>
          <button
            type="button"
            className="button button--secondary"
            disabled={repair.isPending || redecidePending}
            onClick={() => {
              onOpenChange(false);
              setReasonError(false);
              repair.reset();
            }}
          >
            Annuler
          </button>
        </form>
      )}
      {errorMessage ? <p role="alert">{errorMessage}</p> : null}
    </div>
  );
}

function RoutingReview({
  routing,
  subjectId,
  productionRunId,
  repairIssues,
  pendingReferenceUrls,
}: {
  routing: ProductionRoutingProjection;
  subjectId?: string;
  productionRunId?: string;
  repairIssues?: RoutingRepairIssue[];
  pendingReferenceUrls?: Set<string>;
}) {
  return subjectId ? (
    <RoutingReviewWithSubject
      routing={routing}
      subjectId={subjectId}
      productionRunId={productionRunId}
      repairIssues={repairIssues}
      pendingReferenceUrls={pendingReferenceUrls}
    />
  ) : (
    <RoutingReviewContent
      routing={routing}
      repairIssues={repairIssues}
      pendingReferenceUrls={pendingReferenceUrls}
    />
  );
}

function RoutingReviewWithSubject({
  routing,
  subjectId,
  productionRunId,
  repairIssues,
  pendingReferenceUrls,
}: {
  routing: ProductionRoutingProjection;
  subjectId: string;
  productionRunId?: string;
  repairIssues?: RoutingRepairIssue[];
  pendingReferenceUrls?: Set<string>;
}) {
  const redecideMutation = useRedecideSubjectProductionRouting(subjectId);
  const [redecisionMessage, setRedecisionMessage] = useState<string | null>(
    null,
  );
  const [resumeRouting, setResumeRouting] =
    useState<ProductionRoutingProjection | null>(null);
  const redecisionBody =
    routing.decision_id &&
    routing.decision_hash &&
    routing.pipeline_generation !== undefined &&
    routing.run_version !== undefined
      ? {
          expected_routing_decision_id: routing.decision_id,
          expected_decision_hash: routing.decision_hash,
          expected_pipeline_generation: routing.pipeline_generation,
          expected_run_version: routing.run_version,
        }
      : null;

  async function redecide(
    showInReview = true,
    retryRouting?: ProductionRoutingProjection,
  ): Promise<string> {
    const body = retryRouting
      ? retryRouting.decision_id &&
        retryRouting.decision_hash &&
        retryRouting.pipeline_generation !== undefined &&
        retryRouting.run_version !== undefined
        ? {
            expected_routing_decision_id: retryRouting.decision_id,
            expected_decision_hash: retryRouting.decision_hash,
            expected_pipeline_generation: retryRouting.pipeline_generation,
            expected_run_version: retryRouting.run_version,
          }
        : null
      : redecisionBody;
    if (!body) return "La situation a changé, rechargez la page.";
    if (showInReview) setRedecisionMessage(null);
    try {
      const result = await redecideMutation.mutateAsync(body);
      const dispatchFailed = result.resume?.status === "dispatch_failed";
      if (dispatchFailed) setResumeRouting(result.routing);
      else if (retryRouting) setResumeRouting(null);
      const message = dispatchFailed
        ? "Routage débloqué, mais la reprise n'a pas pu être lancée."
        : retryRouting
          ? "La production reprend."
          : result.routing.status === "decided"
            ? `Routage débloqué : format ${result.routing.publication_kind === "article" ? "article" : "brève"}. ${result.resumed ? "La production reprend." : "Relancez la production depuis l'onglet."}`
            : "Le routage reste bloqué : vérifiez les sources restantes.";
      if (showInReview) setRedecisionMessage(message);
      return message;
    } catch (error) {
      const message = apiErrorMessage(error);
      if (showInReview) setRedecisionMessage(message);
      return message;
    }
  }

  return (
    <RoutingReviewContent
      routing={routing}
      subjectId={subjectId}
      productionRunId={productionRunId}
      repairIssues={repairIssues}
      pendingReferenceUrls={pendingReferenceUrls}
      redecisionBodyAvailable={Boolean(redecisionBody)}
      redecisionPending={redecideMutation.isPending}
      redecisionMessage={redecisionMessage}
      onRowFormOpen={() => setRedecisionMessage(null)}
      canRetryResume={Boolean(resumeRouting)}
      onRedecide={() => void redecide()}
      onRetryResume={() => {
        if (resumeRouting) void redecide(true, resumeRouting);
      }}
      onWaiverSuccess={() => redecide(false)}
    />
  );
}

function RoutingReviewContent({
  routing,
  subjectId,
  productionRunId,
  repairIssues,
  pendingReferenceUrls,
  redecisionBodyAvailable = false,
  redecisionPending = false,
  redecisionMessage,
  canRetryResume = false,
  onRedecide,
  onRetryResume,
  onWaiverSuccess,
  onRowFormOpen,
}: {
  routing: ProductionRoutingProjection;
  subjectId?: string;
  productionRunId?: string;
  repairIssues?: RoutingRepairIssue[];
  pendingReferenceUrls?: Set<string>;
  redecisionBodyAvailable?: boolean;
  redecisionPending?: boolean;
  redecisionMessage?: string | null;
  canRetryResume?: boolean;
  onRedecide?: () => void;
  onRetryResume?: () => void;
  onWaiverSuccess?: () => Promise<string>;
  onRowFormOpen?: () => void;
}) {
  const reasonCode = routing.reason_code;
  const chronologySources = routing.sources.filter(
    (source) => source.failure_code === "brief_chronology_source_undated",
  );
  const blockingSources =
    reasonCode === "brief_evidence_chronology_missing"
      ? chronologySources
      : routing.sources.filter(isBlockingSource);
  const warningSources =
    reasonCode === "brief_evidence_chronology_missing"
      ? []
      : routing.sources.filter((source) => !isBlockingSource(source));
  const action = actionForReason(reasonCode);
  const hasSourceActions = Boolean(subjectId && blockingSources.length);
  const hasRecomputeGuidance =
    reasonCode === "critical_source_inaccessible" ||
    reasonCode === "critical_source_unreadable" ||
    reasonCode === "critical_source_alternative_provenance" ||
    reasonCode === "brief_evidence_chronology_missing" ||
    reasonCode === "critical_source_missing" ||
    reasonCode === "incomplete_extraction" ||
    reasonCode === "provenance_mismatch" ||
    reasonCode === "missing_extraction_artifact" ||
    reasonCode === "invalid_extraction_artifact" ||
    reasonCode === "missing_relevance_artifact" ||
    reasonCode === "invalid_relevance_artifact" ||
    reasonCode === "incomplete_projection";

  return (
    <div className="production-routing__review" role="status">
      <p>
        <strong>Routage bloqué</strong> — {reviewCause(reasonCode)}
      </p>
      {subjectId && redecisionBodyAvailable ? (
        <button
          type="button"
          className="button"
          disabled={redecisionPending}
          onClick={onRedecide}
        >
          Relancer le routage
        </button>
      ) : null}
      {redecisionMessage ? <p role="status">{redecisionMessage}</p> : null}
      {canRetryResume ? (
        <button
          type="button"
          className="button button--secondary"
          disabled={redecisionPending}
          onClick={onRetryResume}
        >
          Relancer la reprise
        </button>
      ) : null}
      {reasonCode === "brief_evidence_chronology_missing" ? (
        chronologySources.length > 0 ? (
          <p>
            Aucune date vérifiée n’est disponible pour ces sources CORE/PRIMARY
            :
          </p>
        ) : (
          <>
            <p>
              Les événements extraits ne permettent pas d’établir une
              chronologie datée admissible.
            </p>
            <p>
              Une date vérifiée peut exister, mais l’événement correspondant
              n’est pas admissible pour la brève.
            </p>
            <p>
              Une acquisition de source datée ou une date de publication
              admissible est nécessaire.
            </p>
          </>
        )
      ) : null}
      {blockingSources.length ? (
        <ProductionRoutingSourceList
          sources={blockingSources}
          reasonCode={reasonCode}
          subjectId={subjectId}
          productionRunId={productionRunId}
          redecidePending={redecisionPending}
          onWaiverSuccess={
            redecisionBodyAvailable ? onWaiverSuccess : undefined
          }
          onRowFormOpen={onRowFormOpen}
          repairIssues={repairIssues}
          pendingReferenceUrls={pendingReferenceUrls}
        />
      ) : null}
      {hasSourceActions ? (
        <>
          <p>
            Après une action, le routage est recalculé ; les sources archivées
            et l’historique sont conservés.
          </p>
        </>
      ) : (
        <>
          {action ? <p>{action}</p> : null}
          {hasRecomputeGuidance ? (
            <>
              <p>
                Après l’action, le routage sera recalculé à partir de
                l’extraction, puis les étapes suivantes.
              </p>
              <p>
                Les sources archivées, leurs empreintes et l’historique seront
                conservés.
              </p>
            </>
          ) : null}
        </>
      )}
      {warningSources.length ? (
        <div>
          <p>
            <strong>Avertissement :</strong> les pertes de sources secondaires
            ou non critiques n’empêchent pas le routage.
          </p>
          <ProductionRoutingSourceList
            sources={warningSources}
            reasonCode={reasonCode}
            warning
          />
        </div>
      ) : null}
    </div>
  );
}

export function ProductionRoutingDetails({
  routing,
  subjectId,
  productionRunId,
}: {
  routing?: ProductionRoutingProjection | null;
  subjectId?: string;
  productionRunId?: string;
}) {
  return subjectId ? (
    <ProductionRoutingDetailsWithRepairs
      routing={routing}
      subjectId={subjectId}
      productionRunId={productionRunId}
    />
  ) : (
    <ProductionRoutingDetailsContent
      routing={routing}
      productionRunId={productionRunId}
    />
  );
}

function ProductionRoutingDetailsWithRepairs({
  routing,
  subjectId,
  productionRunId,
}: {
  routing?: ProductionRoutingProjection | null;
  subjectId: string;
  productionRunId?: string;
}) {
  const repairs = useQuery({
    queryKey: ["production-repairs", subjectId],
    queryFn: () => getSubjectProductionRepairs(subjectId ?? ""),
    enabled: Boolean(subjectId),
    staleTime: 30_000,
  });
  const repairIssues: RoutingRepairIssue[] = [
    ...(repairs.data?.supplemental_source_issues ?? []),
    ...(repairs.data?.issues ?? []),
  ];
  const pendingRebuildIssues = repairIssues.filter(
    (issue) => requiresReferenceRebuild(issue) && Boolean(issue.source_url),
  );
  const pendingReferenceUrls = new Set(
    pendingRebuildIssues.flatMap((issue) =>
      issue.source_url ? [issue.source_url] : [],
    ),
  );
  return (
    <ProductionRoutingDetailsContent
      routing={routing}
      subjectId={subjectId}
      productionRunId={productionRunId}
      repairIssues={repairIssues}
      pendingRebuildIssues={pendingRebuildIssues}
      pendingReferenceUrls={pendingReferenceUrls}
    />
  );
}

function ProductionRoutingDetailsContent({
  routing,
  subjectId,
  productionRunId,
  repairIssues = [],
  pendingRebuildIssues = [],
  pendingReferenceUrls = new Set<string>(),
}: {
  routing?: ProductionRoutingProjection | null;
  subjectId?: string;
  productionRunId?: string;
  repairIssues?: RoutingRepairIssue[];
  pendingRebuildIssues?: RoutingRepairIssue[];
  pendingReferenceUrls?: Set<string>;
}) {
  const confirmedCount = routing?.confirmed_ioc_count;
  return (
    <section
      className="production-routing production-state-transfer"
      id="production-routing-card"
      aria-labelledby="production-routing-heading"
    >
      <h3 id="production-routing-heading">
        {routing?.status === "needs_review"
          ? "Sources bloquant le routage"
          : "Format de publication"}
      </h3>
      {subjectId && pendingRebuildIssues.length ? (
        <PendingReferenceRebuildNotice
          subjectId={subjectId}
          issues={pendingRebuildIssues}
        />
      ) : null}
      {routing?.status === "needs_review" ? null : (
        <p>{`Format : ${formatLabel(routing ?? undefined)}`}</p>
      )}
      {routing?.status === "needs_review" ? (
        <RoutingReview
          routing={routing}
          subjectId={subjectId}
          productionRunId={productionRunId}
          repairIssues={repairIssues}
          pendingReferenceUrls={pendingReferenceUrls}
        />
      ) : null}
      <details>
        <summary>Détail diagnostic</summary>
        <dl>
          <div>
            <dt>Format</dt>
            <dd>{formatLabel(routing ?? undefined)}</dd>
          </div>
          <div>
            <dt>Motif</dt>
            <dd>{routing?.reason_code ?? "Pas encore disponible"}</dd>
          </div>
          <div>
            <dt>Politique</dt>
            <dd>{routing?.policy_version ?? "Pas encore disponible"}</dd>
          </div>
          <div>
            <dt>IOC pertinents :</dt>
            <dd>
              {confirmedCount === null || confirmedCount === undefined
                ? "Pas encore disponible"
                : confirmedCount}
            </dd>
          </div>
          <div>
            <dt>Vérification de l’extraction</dt>
            <dd>
              {extractionLabel(
                routing?.extraction_verification_state ?? "not_yet",
              )}
            </dd>
          </div>
          <div>
            <dt>Sources</dt>
            <dd>
              {routing?.sources.length ? (
                <ul>
                  {routing.sources.map((source, index) => {
                    const link = sourceLink(source.source_url);
                    return (
                      <li
                        key={`${source.source_id ?? link.href ?? link.label}-${index}`}
                      >
                        {link.href ? (
                          <a href={link.href} rel="noreferrer" target="_blank">
                            {link.label}
                          </a>
                        ) : (
                          link.label
                        )}
                        <p>
                          {source.source_id
                            ? `Source : ${source.source_id} · `
                            : ""}
                          <code>{source.failure_code}</code>
                          {source.error_code ? (
                            <>
                              {" · "}
                              <code>{source.error_code}</code>
                            </>
                          ) : null}
                          {" · "}
                          {source.tier} / {source.criticality}
                          {` · ${source.criticality_reason}`}
                          {source.editorial_role
                            ? ` / ${source.editorial_role}`
                            : ""}
                          {source.acquisition_method
                            ? ` · ${source.acquisition_method}`
                            : ""}
                          {source.collection_state
                            ? ` · ${source.collection_state}`
                            : ""}
                          {source.remaining_control_code
                            ? ` · ${source.remaining_control_code}`
                            : ""}
                          {source.human_waiver_path
                            ? ` · ${source.human_waiver_path}`
                            : ""}
                          {` · ${source.policy_version}`}
                        </p>
                      </li>
                    );
                  })}
                </ul>
              ) : (
                "Aucun diagnostic de source"
              )}
            </dd>
          </div>
        </dl>
      </details>
    </section>
  );
}
