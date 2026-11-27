import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { useState } from "react";

import { ApiError } from "../../api/editions";
import {
  getPublicationArtifactVersion,
  type HistoricalPublicationArtifactResponse,
} from "../../api/production";
import {
  getEditorialCompositionStatus,
  getEditorialPdfStatus,
  getEditorialWorkspaceSnapshot,
  regenerateEditorialPdf,
} from "../../api/editorialWorkspace";
import { Link } from "../../routing";
import { PublicationDocumentView } from "../publication/PublicationDocumentView";
import { publicationDocumentBody } from "../publication/publicationArtifactDisplay";
import { isPublicationDocument } from "../publication/publicationArtifactSchemas";
import { editorialReadOnlyReasonText } from "../publication/publicationReadOnly";
import { EditorialWorkspaceLayout } from "./EditorialWorkspaceLayout";
import { useEditorialDrafts } from "./EditorialDrafts";
import { EditorialWorkspaceStatus } from "./EditorialWorkspaceStatus";
import { manualEditOperationFor } from "./manualEditOperation";
import { editorialWorkspaceQueryKeys } from "./editorialWorkspaceQueries";
import { useManualEditorialEdit } from "./useManualEditorialEdit";
import { useInsertEditorialParagraph } from "./useInsertEditorialParagraph";
import { useDeleteEditorialParagraph } from "./useDeleteEditorialParagraph";
import "./editorialWorkspace.css";

interface EditorialWorkspacePageProps {
  subjectId: string;
}

export function EditorialWorkspacePage({
  subjectId,
}: EditorialWorkspacePageProps) {
  const publicationArtifactId = new URLSearchParams(window.location.search).get(
    "publication_artifact_id",
  );
  if (publicationArtifactId) {
    return (
      <HistoricalPublicationWorkspacePage
        subjectId={subjectId}
        artifactId={publicationArtifactId}
      />
    );
  }
  return <CurrentEditorialWorkspacePage subjectId={subjectId} />;
}

function HistoricalPublicationWorkspacePage({
  subjectId,
  artifactId,
}: {
  subjectId: string;
  artifactId: string;
}) {
  const historyQuery = useQuery({
    queryKey: ["historical-publication", subjectId, artifactId],
    queryFn: () => getPublicationArtifactVersion(subjectId, artifactId),
    retry: false,
  });
  const currentVersionHref = `/subjects/${encodeURIComponent(subjectId)}/editor`;
  if (historyQuery.isPending) {
    return (
      <section className="editorial-route-state" aria-busy="true">
        <p role="status">Chargement de la version historique…</p>
      </section>
    );
  }
  if (historyQuery.isError || !historyQuery.data) {
    return (
      <section
        className="editorial-route-state"
        aria-labelledby="history-error"
      >
        <h1 id="history-error">Lecture historique indisponible</h1>
        <p role="alert">Cette version ne peut pas être consultée.</p>
        <a className="button button--secondary" href={currentVersionHref}>
          Revenir à la version courante
        </a>
      </section>
    );
  }

  const artifact: HistoricalPublicationArtifactResponse = historyQuery.data;
  const document = isPublicationDocument(artifact.canonical_content)
    ? publicationDocumentBody(artifact.canonical_content)
    : null;
  return (
    <section
      className="editorial-route-state editorial-route-state--historical"
      aria-labelledby="history-heading"
    >
      <header className="editorial-route-state__header">
        <div>
          <p className="editorial-topbar__subject">Version historique</p>
          <h1 id="history-heading">
            Atelier éditorial — version {artifact.version}
          </h1>
        </div>
        <a className="button button--secondary" href={currentVersionHref}>
          Revenir à la version courante
        </a>
      </header>
      {document ? (
        <PublicationDocumentView
          document={document}
          publicationKind={artifact.publication_kind}
          readOnlyReason={artifact.read_only_reason}
        />
      ) : (
        <aside className="editorial-readonly-banner" role="note">
          <strong>
            {artifact.read_only_reason === "historical_version"
              ? "Version historique — lecture seule"
              : "Publication en lecture seule"}
          </strong>
          <p>
            {artifact.read_only_reason
              ? editorialReadOnlyReasonText(artifact.read_only_reason)
              : "Cette publication ne peut pas être affichée dans cette vue."}
          </p>
        </aside>
      )}
    </section>
  );
}

function CurrentEditorialWorkspacePage({
  subjectId,
}: EditorialWorkspacePageProps) {
  const [selectedBlockId, setSelectedBlockId] = useState<string | null>(null);
  const [savedManualEdit, setSavedManualEdit] = useState<{
    proposalId: string;
    artifactVersion: number;
  } | null>(null);
  const snapshotQuery = useQuery({
    queryKey: editorialWorkspaceQueryKeys.snapshot(subjectId),
    queryFn: () => getEditorialWorkspaceSnapshot(subjectId),
    retry: false,
    refetchInterval: ({ state }) =>
      state.data?.impact_status === "pending" ||
      state.data?.impact_status === "running"
        ? 2_500
        : false,
  });
  const snapshotForStatus = snapshotQuery.data;
  const pdfStatusQuery = useQuery({
    queryKey: editorialWorkspaceQueryKeys.pdfStatus(
      subjectId,
      snapshotForStatus?.snapshot_id ?? "pending",
    ),
    queryFn: () => getEditorialPdfStatus(subjectId),
    enabled: snapshotForStatus !== undefined,
    initialData: snapshotForStatus
      ? {
          subject_id: snapshotForStatus.subject_id,
          status: snapshotForStatus.preview_status,
          artifact_id: snapshotForStatus.pdf_artifact_id,
          artifact_version: snapshotForStatus.pdf_artifact_version,
          artifact_input_hash: snapshotForStatus.pdf_artifact_input_hash,
          artifact_canonical_sha256:
            snapshotForStatus.pdf_artifact_canonical_sha256,
          render_id: snapshotForStatus.pdf_render_id,
          render_identity: snapshotForStatus.pdf_render_identity,
          error_code: snapshotForStatus.pdf_error_code,
          error_message: snapshotForStatus.pdf_error_message,
          pdf_url: snapshotForStatus.pdf_url,
        }
      : undefined,
    retry: false,
    refetchInterval: ({ state }) =>
      state.data?.status === "GENERATING" ? 1_500 : false,
  });
  const compositionStatusQuery = useQuery({
    queryKey: editorialWorkspaceQueryKeys.compositionStatus(
      subjectId,
      snapshotForStatus?.snapshot_id ?? "pending",
    ),
    queryFn: () => getEditorialCompositionStatus(subjectId),
    enabled: snapshotForStatus !== undefined,
    retry: false,
  });
  const queryClient = useQueryClient();
  const pdfStatusQueryKey = editorialWorkspaceQueryKeys.pdfStatus(
    subjectId,
    snapshotForStatus?.snapshot_id ?? "pending",
  );
  const regeneratePdfMutation = useMutation({
    mutationFn: () => regenerateEditorialPdf(subjectId),
    onSuccess: (status) => {
      queryClient.setQueryData(pdfStatusQueryKey, status);
    },
  });
  const localDrafts = useEditorialDrafts(snapshotQuery.data);
  const manualEdit = useManualEditorialEdit(subjectId);
  const insertParagraph = useInsertEditorialParagraph(subjectId);
  const deleteParagraph = useDeleteEditorialParagraph(subjectId);

  if (snapshotQuery.isPending) {
    return (
      <section className="editorial-route-state" aria-busy="true">
        <p role="status">Chargement de l’atelier éditorial…</p>
      </section>
    );
  }

  if (snapshotQuery.isError) {
    const error = snapshotQuery.error;
    const accessUnavailable =
      error instanceof ApiError &&
      (error.status === 403 || error.status === 404);
    const staleSnapshot =
      error instanceof ApiError && error.code === "editorial_snapshot_stale";

    if (accessUnavailable) {
      return (
        <section
          className="editorial-route-state"
          aria-labelledby="editorial-route-error"
        >
          <h1 id="editorial-route-error">Atelier éditorial indisponible</h1>
          <p role="alert" aria-label="Atelier éditorial indisponible">
            Cet atelier n’est pas disponible.
          </p>
          <Link to="/editions">Retour aux éditions</Link>
        </section>
      );
    }

    return (
      <section
        className="editorial-route-state"
        aria-labelledby="editorial-route-error"
      >
        <h1 id="editorial-route-error">Lecture de l’atelier impossible</h1>
        <p role="alert">
          {staleSnapshot
            ? "Le document a changé. Rechargez l’atelier."
            : "L’atelier éditorial n’a pas pu être chargé."}
        </p>
        <button
          className="button button--secondary"
          type="button"
          onClick={() => void snapshotQuery.refetch()}
        >
          Réessayer la lecture
        </button>
        <Link to="/editions">Retour aux éditions</Link>
      </section>
    );
  }

  const snapshot = snapshotQuery.data;
  const selectedLocalDraft = selectedBlockId
    ? (localDrafts.drafts[selectedBlockId] ?? "")
    : "";
  const recoverServerDraftText = (blockId: string, text: string) => {
    const block = snapshot.blocks.find((item) => item.block_id === blockId);
    if (block) localDrafts.updateDraft(blockId, text, block.text ?? "");
  };
  const hasNoProducedContent =
    snapshot.blocks.length === 0 && snapshot.enrichments.length === 0;
  if (hasNoProducedContent && !localDrafts.hasDrafts) {
    return (
      <section
        className="editorial-route-state"
        aria-labelledby="editorial-empty-heading"
      >
        <Link to={`/subjects/${subjectId}`}>← Retour au sujet</Link>
        <h1 id="editorial-empty-heading">Atelier éditorial</h1>
        <EditorialWorkspaceStatus
          impactStatus={snapshot.impact_status}
          pdfStatus={snapshot.pdf_status}
        />
        <h2>Aucun contenu produit</h2>
        <p>Aucun contenu n’est disponible pour cette version.</p>
        {snapshot.publication_kind === null ? (
          <p role="note">
            Le type de publication est indéterminé. L’atelier reste en lecture
            seule.
          </p>
        ) : null}
      </section>
    );
  }

  return (
    <>
      <EditorialWorkspaceStatus
        impactStatus={snapshot.impact_status}
        pdfStatus={snapshot.pdf_status}
        showPdfStatus={snapshot.preview_status !== "STALE"}
        showImpactDetails={snapshot.preview_status !== "STALE"}
      />
      {savedManualEdit ? (
        <p
          key={savedManualEdit.proposalId}
          className="editorial-manual-edit-confirmation"
          role="status"
          aria-live="polite"
          data-proposal-id={savedManualEdit.proposalId}
        >
          Enregistré · v{savedManualEdit.artifactVersion}
        </p>
      ) : null}
      {hasNoProducedContent ? (
        <p className="editorial-route-state" role="note">
          Aucun contenu n’est disponible pour cette version. Les brouillons
          conservés restent accessibles dans le plan.
        </p>
      ) : null}
      <EditorialWorkspaceLayout
        subjectId={subjectId}
        snapshot={snapshot}
        pdfStatus={pdfStatusQuery.data}
        pdfStatusUnavailable={pdfStatusQuery.isError}
        pdfRegenerationPending={regeneratePdfMutation.isPending}
        pdfRegenerationError={
          regeneratePdfMutation.error instanceof Error
            ? regeneratePdfMutation.error.message
            : null
        }
        compositionStatus={compositionStatusQuery.data}
        localDrafts={localDrafts}
        selectedBlockId={selectedBlockId}
        localDraftText={selectedLocalDraft}
        onSelectBlock={setSelectedBlockId}
        onLocalDraftChange={recoverServerDraftText}
        onRefresh={() => void snapshotQuery.refetch()}
        onRefreshPdfStatus={() => void pdfStatusQuery.refetch()}
        onRegeneratePdf={() => regeneratePdfMutation.mutate()}
        onInsertParagraph={(input) => insertParagraph.mutateAsync(input)}
        onDeleteParagraph={(input) => deleteParagraph.mutateAsync(input)}
        onSave={async (blockId, text, saveOptions) => {
          const block = snapshot.blocks.find(
            (item) => item.block_id === blockId,
          );
          if (!block)
            throw new Error("Ce bloc n’existe plus dans cette version.");
          const operation = manualEditOperationFor(block);
          if (!operation) {
            throw new Error("Ce bloc ne peut pas être modifié directement.");
          }
          const evidenceRefs = Array.isArray(saveOptions)
            ? saveOptions
            : saveOptions?.evidenceRefs;
          const unsupportedOverride = Array.isArray(saveOptions)
            ? undefined
            : saveOptions?.unsupportedOverride;
          setSavedManualEdit(null);
          const accepted = await manualEdit.mutateAsync({
            occurrenceId: blockId,
            snapshotId: snapshot.snapshot_id,
            operation,
            text,
            evidenceRefs,
            unsupportedOverride,
          });
          setSavedManualEdit({
            proposalId: accepted.id,
            artifactVersion: accepted.artifact_version,
          });
          return accepted.artifact_version;
        }}
      />
    </>
  );
}
