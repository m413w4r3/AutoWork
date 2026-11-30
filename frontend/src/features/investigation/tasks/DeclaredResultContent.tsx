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

function DeclaredFileResult({
  investigationId,
  revision,
}: {
  investigationId: string;
  revision: ResolvedRevision;
}) {
  const content = useWorkspaceFileContent(
    investigationId,
    revision.path,
    revision.sha256,
    { enabled: revision.current },
  );

  return (
    <section aria-label="Fichier de résultat déclaré">
      <h6>Contenu du résultat déclaré</h6>
      <p>
        Fichier : <code>{revision.path}</code>
        <br />
        Révision : <code>{revision.revisionId}</code>
        <br />
        SHA-256 : <code>{revision.sha256}</code>
      </p>
      {!revision.current ? (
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

export function DeclaredResultContent({
  investigationId,
  resultRefs,
}: {
  investigationId: string;
  resultRefs: readonly JsonObject[];
}) {
  const fileRevisionIds = resultRefs.flatMap((reference) =>
    reference.kind === "file" && typeof reference.id === "string"
      ? [reference.id]
      : [],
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

  if (fileRevisionIds.length === 0) return null;
  if (files.isPending) {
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
      {fileRevisionIds.map((revisionId, index) => {
        const revision = resolveRevision(files.data.files, revisionId);
        return revision === null ? (
          <p key={`${revisionId}-${index}`} role="status">
            {isSyncPending || isAutoSyncPending ? (
              "Synchronisation du résultat déclaré…"
            ) : (
              <>
                Résultat soumis mais pas encore synchronisé.{" "}
                <button type="button" onClick={() => syncWorkspace()}>
                  Actualiser
                </button>
              </>
            )}
          </p>
        ) : (
          <DeclaredFileResult
            key={`${revisionId}-${index}`}
            investigationId={investigationId}
            revision={revision}
          />
        );
      })}
    </div>
  );
}
