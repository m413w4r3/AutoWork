import { useEffect, useRef } from "react";

import {
  useSyncWorkspace,
  useWorkspaceFileContent,
  useWorkspaceFiles,
  type WorkspaceFileVersionV1,
  type WorkspaceFileViewV1,
} from "../api/workspace";
import type { JsonObject } from "../api/types";

const MAX_RESULT_TEXT_CHARS = 20_000;

interface ResolvedRevision {
  path: string;
  revisionId: string;
  sha256: string;
  current: boolean;
}

interface DeclaredFileReference {
  kind: "file";
  revisionId: string | null;
  path: string | null;
  sha256: string | null;
}

function normalizeFileReference(reference: JsonObject): DeclaredFileReference {
  const revisionId =
    typeof reference.revision_id === "string" && reference.revision_id.length > 0
      ? reference.revision_id
      : typeof reference.id === "string" && reference.id.length > 0
        ? reference.id
        : null;
  return {
    kind: "file",
    revisionId,
    path: typeof reference.path === "string" ? reference.path : null,
    sha256: typeof reference.sha256 === "string" ? reference.sha256 : null,
  };
}

function resolveRevision(
  files: readonly WorkspaceFileViewV1[],
  revisionId: string,
): ResolvedRevision | null {
  for (const file of files) {
    if (file.revision_id === revisionId) {
      return {
        path: file.path,
        revisionId,
        sha256: file.sha256,
        current: true,
      };
    }
    const historicalRevision: WorkspaceFileVersionV1 | undefined =
      file.history.find((revision) => revision.revision_id === revisionId);
    if (historicalRevision !== undefined) {
      return {
        path: file.path,
        revisionId,
        sha256: historicalRevision.sha256,
        current: false,
      };
    }
  }
  return null;
}

function UnavailableFileReference({
  reference,
  syncing,
  onSync,
}: {
  reference: DeclaredFileReference;
  syncing: boolean;
  onSync: () => void;
}) {
  return (
    <section aria-label="Fichier de résultat déclaré">
      <p role="status">
        {syncing ? (
          "Synchronisation du résultat déclaré…"
        ) : (
          <>
            Résultat soumis mais pas encore synchronisé.{" "}
            {reference.revisionId ? <code>{reference.revisionId}</code> : null}
            {reference.path ? <> — <code>{reference.path}</code></> : null}
            {reference.sha256 ? <> — SHA-256 : <code>{reference.sha256}</code></> : null}
          </>
        )}
      </p>
      {!syncing ? (
        <button type="button" onClick={onSync}>
          Actualiser
        </button>
      ) : null}
    </section>
  );
}

function DeclaredFileResult({
  investigationId,
  reference,
  revision,
}: {
  investigationId: string;
  reference: DeclaredFileReference;
  revision: ResolvedRevision;
}) {
  const hasShaMismatch =
    reference.sha256 !== null && reference.sha256 !== revision.sha256;
  const content = useWorkspaceFileContent(
    investigationId,
    revision.path,
    revision.sha256,
    { enabled: revision.current && !hasShaMismatch },
  );

  return (
    <section aria-label="Fichier de résultat déclaré">
      <h6>Contenu du résultat déclaré</h6>
      <p>
        Fichier : <code>{reference.path ?? revision.path}</code>
        {reference.path && reference.path !== revision.path ? (
          <>
            <br />
            Fichier dans l’espace de travail : <code>{revision.path}</code>
          </>
        ) : null}
        <br />
        Révision : <code>{revision.revisionId}</code>
        <br />
        SHA-256 : <code>{revision.sha256}</code>
        {reference.sha256 ? (
          <>
            <br />
            SHA-256 déclaré : <code>{reference.sha256}</code>
          </>
        ) : null}
      </p>
      {hasShaMismatch ? (
        <p role="alert" className="error-message">
          Empreinte différente : le SHA-256 déclaré ne correspond pas à la
          révision chargée. Le contenu n’est pas rendu.
        </p>
      ) : !revision.current ? (
        <p role="status">
          Le fichier a changé depuis la soumission ; le contenu de cette
          ancienne révision n’est pas disponible.
        </p>
      ) : content.isPending ? (
        <p role="status">Chargement du résultat déclaré…</p>
      ) : content.isError ? (
        <p role="alert" className="error-message">
          Le contenu du résultat déclaré est indisponible pour le moment.
        </p>
      ) : content.data.revision_id !== revision.revisionId ||
        content.data.sha256 !== revision.sha256 ? (
        <p role="status">
          La révision du fichier a changé ; son contenu déclaré ne peut pas être
          confirmé.
        </p>
      ) : content.data.metadata_only ? (
        <p role="status">
          Le fichier est trop volumineux pour être prévisualisé dans cette vue.
        </p>
      ) : content.data.text === null ? (
        <p role="status">
          Ce fichier ne contient pas de texte lisible dans cette vue.
        </p>
      ) : (
        <>
          <pre className="m24-declared-result__text">
            {content.data.text.slice(0, MAX_RESULT_TEXT_CHARS)}
          </pre>
          {content.data.text.length > MAX_RESULT_TEXT_CHARS ? (
            <p role="status">
              Contenu tronqué : seuls les 20 000 premiers caractères sont
              affichés.
            </p>
          ) : null}
        </>
      )}
    </section>
  );
}

function rawReferenceLabel(reference: JsonObject): string {
  return JSON.stringify(reference);
}

export function DeclaredResultContent({
  investigationId,
  resultRefs,
}: {
  investigationId: string;
  resultRefs: readonly JsonObject[];
}) {
  const fileReferences = resultRefs
    .filter((reference) => reference.kind === "file")
    .map(normalizeFileReference);
  const fileRevisionIds = fileReferences.flatMap((reference) =>
    reference.revisionId === null ? [] : [reference.revisionId],
  );
  const files = useWorkspaceFiles(
    investigationId,
    { limit: 500 },
    { enabled: fileRevisionIds.length > 0 },
  );
  const { mutate: syncWorkspace, isPending: isSyncPending } =
    useSyncWorkspace(investigationId);
  const autoSyncAttemptedFor = useRef<string | null>(null);
  const fileRevisionKey = JSON.stringify([investigationId, fileRevisionIds]);
  const hasMissingRevision =
    files.data !== undefined &&
    fileRevisionIds.some(
      (revisionId) => resolveRevision(files.data.files, revisionId) === null,
    );
  const isAutoSyncPending =
    hasMissingRevision && autoSyncAttemptedFor.current !== fileRevisionKey;

  useEffect(() => {
    if (
      !files.isSuccess ||
      !hasMissingRevision ||
      autoSyncAttemptedFor.current === fileRevisionKey
    ) {
      return;
    }
    autoSyncAttemptedFor.current = fileRevisionKey;
    syncWorkspace();
  }, [files.isSuccess, fileRevisionKey, hasMissingRevision, syncWorkspace]);

  if (resultRefs.length === 0) return null;
  if (fileRevisionIds.length > 0 && files.isPending) {
    return <p role="status">Chargement des fichiers de résultat déclarés…</p>;
  }
  if (files.isError) {
    return (
      <p role="alert" className="error-message">
        Les fichiers de résultat déclarés sont indisponibles pour le moment.
      </p>
    );
  }

  return (
    <div className="m24-declared-result">
      {resultRefs.map((reference, index) => {
        if (reference.kind !== "file") {
          return (
            <p key={`other-${index}`} role="status">
              {typeof reference.kind === "string"
                ? reference.kind
                : "Référence"} : non rendu — <code>{rawReferenceLabel(reference)}</code>
            </p>
          );
        }

        const fileReference = normalizeFileReference(reference);
        if (fileReference.revisionId === null) {
          return (
            <p key={`missing-${index}`} role="status">
              Référence sans révision : <code>{rawReferenceLabel(reference)}</code>
            </p>
          );
        }

        const revision =
          files.data === undefined || files.isError
            ? null
            : resolveRevision(files.data.files, fileReference.revisionId);
        if (revision === null) {
          return (
            <UnavailableFileReference
              key={`${fileReference.revisionId}-${index}`}
              reference={fileReference}
              syncing={isSyncPending || isAutoSyncPending}
              onSync={() => syncWorkspace()}
            />
          );
        }

        return (
          <DeclaredFileResult
            key={`${fileReference.revisionId}-${index}`}
            investigationId={investigationId}
            reference={fileReference}
            revision={revision}
          />
        );
      })}
    </div>
  );
}
