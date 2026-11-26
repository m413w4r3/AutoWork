import { useState, type FormEvent } from "react";
import { useQueryClient } from "@tanstack/react-query";

import { ApiError } from "../../api/editions";
import {
  archiveManualSourceContent,
  type CollectedSource,
} from "../../api/collection";
import {
  acquireSourceAddition,
  recordSourceAdditionCandidate,
  usePromoteSubjectSourceAdditions,
  useRedecideSubjectProductionRouting,
  selectSourceAddition,
  rebuildSubjectReferences,
  type SubjectProductionRoutingRedecisionRequest,
} from "../../api/production";

type SourceTier = "core" | "supporting" | "technical";
type EditorialRole =
  "primary" | "corroboration" | "context" | "counter_analysis";

function isHttpUrl(value: string): boolean {
  try {
    const url = new URL(value);
    return url.protocol === "http:" || url.protocol === "https:";
  } catch {
    return false;
  }
}

function errorMessage(error: unknown): string {
  if (error instanceof ApiError) {
    const detailMessage = error.details?.message;
    const detailCode = error.details?.code;
    const display =
      typeof detailMessage === "string"
        ? detailMessage
        : typeof detailCode === "string"
          ? detailCode
          : error.message;
    return display.replace(/\p{Cc}/gu, " ").slice(0, 400);
  }
  return error instanceof Error
    ? error.message
    : "La source n’a pas pu être ajoutée.";
}

function assertArchiveSucceeded(source: CollectedSource): void {
  if (["archived", "extracted", "completed"].includes(source.state)) return;
  const reason = (source.error_reason ?? "Erreur inconnue")
    .replace(/[\p{Cc}\s]+/gu, " ")
    .trim()
    .slice(0, 400);
  throw new Error(
    `Le fichier n’a pas pu être lu : ${reason}. Essayez une version HTML de la page ou un PDF plus léger.`,
  );
}

async function fileToBase64(file: File): Promise<string> {
  return new Promise((resolve, reject) => {
    const reader = new FileReader();
    reader.onload = () => {
      if (typeof reader.result !== "string") {
        reject(new Error("Le fichier n’a pas pu être lu."));
        return;
      }
      const separator = reader.result.indexOf(",");
      if (separator < 0) {
        reject(new Error("Le fichier n’a pas pu être encodé."));
        return;
      }
      resolve(reader.result.slice(separator + 1));
    };
    reader.onerror = () =>
      reject(reader.error ?? new Error("Le fichier n’a pas pu être lu."));
    reader.readAsDataURL(file);
  });
}

export function RoutingSourceAdditionForm({
  subjectId,
  productionRunId,
  initialUrl = "",
  initialTier = "core",
  initialEditorialRole = "primary",
  requireManualFile = false,
  collectionId,
  unreadableArchivedContent = false,
  mode = "replacement",
  onCancel,
}: {
  subjectId?: string;
  productionRunId?: string;
  initialUrl?: string;
  initialTier?: SourceTier;
  initialEditorialRole?: EditorialRole;
  requireManualFile?: boolean;
  collectionId?: string;
  unreadableArchivedContent?: boolean;
  mode?: "content" | "replacement";
  onCancel?: () => void;
}) {
  const [url, setUrl] = useState(initialUrl);
  const [tier, setTier] = useState<SourceTier>(initialTier);
  const [editorialRole, setEditorialRole] =
    useState<EditorialRole>(initialEditorialRole);
  const [manualFile, setManualFile] = useState<File | null>(null);
  const [status, setStatus] = useState<string | null>(null);
  const [pending, setPending] = useState(false);
  const [resumeRequest, setResumeRequest] =
    useState<SubjectProductionRoutingRedecisionRequest | null>(null);
  const queryClient = useQueryClient();

  const currentSubjectId = subjectId ?? "";
  const promoteMutation = usePromoteSubjectSourceAdditions(currentSubjectId);
  const redecideMutation =
    useRedecideSubjectProductionRouting(currentSubjectId);
  if (!subjectId) return null;

  async function submit(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    const candidateUrl = url.trim();
    if (!isHttpUrl(candidateUrl)) {
      setStatus("Saisissez une URL http ou https valide.");
      return;
    }
    const runId = productionRunId ?? "";
    if (!runId && mode !== "content") {
      setStatus("L’identifiant du run est indisponible.");
      return;
    }

    const requestId = crypto.randomUUID();
    const role = tier === "core" ? "primary" : editorialRole;
    const request = {
      production_run_id: runId,
      request_id: requestId,
      url: candidateUrl,
    };
    setPending(true);
    setStatus(
      mode === "content"
        ? "Archivage de la page…"
        : "Enregistrement de la source…",
    );
    try {
      if (mode === "content") {
        if (!collectionId || !manualFile) {
          setStatus("Le fichier ou la collection à réparer est indisponible.");
          return;
        }
        const archived = await archiveManualSourceContent(
          currentSubjectId,
          collectionId,
          {
            content: manualFile,
            declaredMimeType: manualFile.type || "text/html",
            finalUrl: candidateUrl,
          },
        );
        assertArchiveSucceeded(archived);
        const rebuilt = await rebuildSubjectReferences(currentSubjectId, {
          resume: true,
        });
        await Promise.all([
          queryClient.invalidateQueries({
            queryKey: ["production", currentSubjectId],
          }),
          queryClient.invalidateQueries({
            queryKey: ["production-repairs", currentSubjectId],
          }),
        ]);
        setStatus(
          rebuilt.resume_error
            ? "Page archivée et références reconstruites, mais la reprise a échoué : relancez la production."
            : "Page archivée ; références reconstruites, la production reprend à l’extraction.",
        );
        return;
      }
      if (!runId) {
        setStatus("L’identifiant du run est indisponible.");
        return;
      }
      await recordSourceAdditionCandidate(currentSubjectId, {
        ...request,
        origin: manualFile ? "manual_archive" : "operator_url",
        kind: tier === "technical" ? "technical_resource" : "publication",
        tier,
        editorial_role: role,
      });
      setStatus("Source enregistrée. Sélection…");
      await selectSourceAddition(currentSubjectId, {
        ...request,
        criterion: "Source de remplacement fournie par l’opérateur",
      });
      setStatus("Source sélectionnée. Collecte…");
      const acquired = await acquireSourceAddition(currentSubjectId, {
        ...request,
        ...(manualFile
          ? {
              manual_content_base64: await fileToBase64(manualFile),
              declared_mime_type: manualFile.type || "text/html",
              final_url: candidateUrl,
            }
          : {}),
      });
      if (acquired.refusal) {
        setStatus(`${acquired.refusal.code} — ${acquired.refusal.reason}`);
        return;
      }
      const plan = acquired.promotion_plan;
      if (!plan) {
        setStatus("Source acquise, extraction en attente.");
        return;
      }
      setStatus("Source acquise. Relance du routage…");
      const promoted = await promoteMutation.mutateAsync({
        production_run_id: runId,
        request_id: requestId,
        expected_pipeline_generation: plan.pipeline_generation,
        base_artifacts: plan.base_artifacts.map(
          ({ stage, artifact_id, canonical_sha256 }) => ({
            stage,
            artifact_id,
            canonical_sha256,
          }),
        ),
        manifest_hash: plan.source_additions_hash,
      });
      const dispatchFailed = promoted.resume?.status === "dispatch_failed";
      const routing = promoted.routing;
      const retryRequest =
        routing?.decision_id &&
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
      setResumeRequest(dispatchFailed ? retryRequest : null);
      setStatus(
        dispatchFailed
          ? "Routage débloqué, mais la reprise n'a pas pu être lancée."
          : routing?.status === "decided"
            ? "Source ajoutée, routage débloqué."
            : "Source ajoutée ; le routage reste bloqué : écartez ou remplacez les sources restantes.",
      );
    } catch (error) {
      setStatus(errorMessage(error));
    } finally {
      setPending(false);
    }
  }

  async function retryResume() {
    if (!resumeRequest) return;
    setPending(true);
    setStatus("Relance de la reprise…");
    try {
      const result = await redecideMutation.mutateAsync(resumeRequest);
      const dispatchFailed = result.resume?.status === "dispatch_failed";
      const routing = result.routing;
      const nextRequest =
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
      setResumeRequest(dispatchFailed ? nextRequest : null);
      setStatus(
        dispatchFailed
          ? "Routage débloqué, mais la reprise n'a pas pu être lancée."
          : "La production reprend.",
      );
    } catch (error) {
      setStatus(errorMessage(error));
    } finally {
      setPending(false);
    }
  }

  return (
    <div className="production-routing__source-addition">
      {mode === "content" ? (
        <p>
          {unreadableArchivedContent
            ? "La copie archivée de cette page est illisible. Enregistrez la page depuis votre navigateur (Fichier › Enregistrer sous) puis joignez-la ici ; l’ancienne copie reste dans l’historique."
            : "Enregistrez la page depuis votre navigateur (Fichier › Enregistrer sous) puis joignez-la ici."}
        </p>
      ) : (
        <p>Remplacer par une autre source</p>
      )}
      <form onSubmit={(event) => void submit(event)}>
        <label>
          URL
          <input
            required
            readOnly={mode === "content"}
            type="url"
            value={url}
            onChange={(event) => setUrl(event.currentTarget.value)}
          />
        </label>
        {mode === "content" ? null : (
          <>
            <label>
              Niveau
              <select
                value={tier}
                onChange={(event) => {
                  const nextTier = event.currentTarget.value as SourceTier;
                  setTier(nextTier);
                  if (nextTier === "core") setEditorialRole("primary");
                }}
              >
                <option value="core">CORE</option>
                <option value="supporting">SUPPORTING</option>
                <option value="technical">TECHNICAL</option>
              </select>
            </label>
            <label>
              Rôle éditorial
              <select
                disabled={tier === "core"}
                value={tier === "core" ? "primary" : editorialRole}
                onChange={(event) =>
                  setEditorialRole(event.currentTarget.value as EditorialRole)
                }
              >
                <option value="primary">PRIMARY</option>
                <option value="corroboration">CORROBORATION</option>
                <option value="context">CONTEXT</option>
                <option value="counter_analysis">COUNTER_ANALYSIS</option>
              </select>
            </label>
          </>
        )}
        <label>
          {mode === "content"
            ? "Page enregistrée (HTML ou PDF)"
            : "Contenu fourni manuellement"}
          <input
            type="file"
            accept=".html,.htm,.txt,.md,.pdf,.json"
            required={requireManualFile}
            onChange={(event) =>
              setManualFile(event.currentTarget.files?.[0] ?? null)
            }
          />
        </label>
        {manualFile ? (
          <p>
            {manualFile.name} —{" "}
            {new Intl.NumberFormat("fr-FR").format(manualFile.size)} octets
          </p>
        ) : null}
        <button type="submit" className="button" disabled={pending}>
          {mode === "content" ? "Envoyer le contenu" : "Ajouter la source"}
        </button>
        {onCancel ? (
          <button
            type="button"
            className="button button--secondary"
            disabled={pending}
            onClick={onCancel}
          >
            Annuler
          </button>
        ) : null}
      </form>
      {status ? <p role="status">{status}</p> : null}
      {resumeRequest ? (
        <button
          type="button"
          className="button button--secondary"
          disabled={pending}
          onClick={() => void retryResume()}
        >
          Relancer la reprise
        </button>
      ) : null}
    </div>
  );
}
