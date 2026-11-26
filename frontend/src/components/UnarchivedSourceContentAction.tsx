import { useMutation, useQueryClient } from "@tanstack/react-query";
import { useState } from "react";

import {
  archiveManualSourceContent,
  type CollectedSource,
} from "../api/collection";
import { ApiError } from "../api/editions";

export function UnarchivedSourceContentAction({
  subjectId,
  collectionId,
}: {
  subjectId: string;
  collectionId: string;
}) {
  const queryClient = useQueryClient();
  const [open, setOpen] = useState(false);
  const [file, setFile] = useState<File | null>(null);
  const [archived, setArchived] = useState(false);
  const upload = useMutation({
    mutationFn: async (content: File) => {
      const source = await archiveManualSourceContent(subjectId, collectionId, {
        content,
        declaredMimeType: content.type || "text/html",
      });
      assertArchiveSucceeded(source);
      return source;
    },
    onSuccess: async () => {
      setArchived(true);
      setOpen(false);
      await Promise.all([
        queryClient.invalidateQueries({ queryKey: ["production", subjectId] }),
        queryClient.invalidateQueries({
          queryKey: ["production-repairs", subjectId],
        }),
      ]);
    },
  });

  if (archived) return <span role="status">Contenu archivé</span>;

  return (
    <div className="unarchived-source-content-action">
      {!open ? (
        <button
          type="button"
          className="button button--secondary"
          onClick={() => setOpen(true)}
        >
          Fournir le contenu
        </button>
      ) : (
        <form
          onSubmit={(event) => {
            event.preventDefault();
            if (file) upload.mutate(file);
          }}
        >
          <p>
            Enregistrez la page depuis votre navigateur (Fichier › Enregistrer
            sous) puis joignez-la ici.
          </p>
          <label>
            Page enregistrée (HTML ou PDF)
            <input
              type="file"
              accept=".html,.htm,.txt,.md,.pdf,.json"
              required
              onChange={(event) =>
                setFile(event.currentTarget.files?.[0] ?? null)
              }
            />
          </label>
          {file ? (
            <p>
              {file.name} — {new Intl.NumberFormat("fr-FR").format(file.size)}{" "}
              octets
            </p>
          ) : null}
          <button
            type="submit"
            className="button"
            disabled={!file || upload.isPending}
          >
            {upload.isPending ? "Envoi…" : "Envoyer"}
          </button>
          <button
            type="button"
            className="button button--secondary"
            disabled={upload.isPending}
            onClick={() => {
              setOpen(false);
              setFile(null);
              upload.reset();
            }}
          >
            Annuler
          </button>
          {upload.error ? (
            <p className="error-message" role="alert">
              {upload.error instanceof ApiError
                ? `${upload.error.message} (${upload.error.code})`
                : upload.error instanceof Error
                  ? upload.error.message
                  : String(upload.error)}
            </p>
          ) : null}
        </form>
      )}
    </div>
  );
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
