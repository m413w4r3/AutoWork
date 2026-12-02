import { useState, type ChangeEvent } from "react";

import {
  createIdempotencyKey,
  useUploadWorkspaceScreenshot,
  useWorkspaceScreenshots,
  workspaceScreenshotContentPath,
} from "../api";
import { formatTimestamp } from "./workspaceLabels";

const MAX_SCREENSHOT_BYTES = 5 * 1024 * 1024;
const ALLOWED_TYPES = new Set(["image/png", "image/jpeg", "image/webp"]);

export function WorkspaceScreenshotsPanel({
  investigationId,
}: {
  investigationId: string;
}) {
  const screenshots = useWorkspaceScreenshots(investigationId);
  const upload = useUploadWorkspaceScreenshot(investigationId);
  const [uploadError, setUploadError] = useState<string | null>(null);

  function handleFileChange(event: ChangeEvent<HTMLInputElement>) {
    const file = event.currentTarget.files?.[0];
    event.currentTarget.value = "";
    setUploadError(null);
    if (!file) return;
    if (!ALLOWED_TYPES.has(file.type)) {
      setUploadError("Choisissez une image PNG, JPEG ou WebP.");
      return;
    }
    if (file.size < 1 || file.size > MAX_SCREENSHOT_BYTES) {
      setUploadError("L’image doit peser au maximum 5 Mio.");
      return;
    }
    upload.mutate({ file, idempotencyKey: createIdempotencyKey() });
  }

  return (
    <section className="workspace-notes__section" aria-labelledby="workspace-images-heading">
      <h2 id="workspace-images-heading">Captures de l’opérateur</h2>
      <p>
        PNG, JPEG ou WebP · 5 Mio maximum. Ces images sont des contributions
        humaines non probantes.
      </p>
      <label>
        Ajouter une image
        <input
          type="file"
          accept="image/png,image/jpeg,image/webp"
          onChange={handleFileChange}
          disabled={upload.isPending}
          aria-label="Ajouter une image au workspace"
        />
      </label>
      {upload.isPending ? <p role="status">Envoi de la capture…</p> : null}
      {uploadError ? <p className="error-message" role="alert">{uploadError}</p> : null}
      {upload.error ? (
        <p className="error-message" role="alert">
          La capture n’a pas pu être ajoutée : {upload.error.message}
        </p>
      ) : null}
      {screenshots.isPending ? <p role="status">Chargement des captures…</p> : null}
      {screenshots.error ? (
        <p className="error-message" role="status">
          Les captures du workspace n’ont pas pu être lues : {screenshots.error.message}
        </p>
      ) : null}
      {screenshots.data?.screenshots.length === 0 ? <p>Aucune capture ajoutée.</p> : null}
      {screenshots.data && screenshots.data.screenshots.length > 0 ? (
        <ul className="workspace-screenshots__list">
          {screenshots.data.screenshots.map((screenshot) => (
            <li key={screenshot.id} className="workspace-screenshots__item">
              <img
                src={workspaceScreenshotContentPath(investigationId, screenshot.id)}
                alt={`Capture opérateur ${screenshot.path}`}
                loading="lazy"
              />
              <div>
                <p>{screenshot.provenance} · non probante</p>
                <p>
                  Ajoutée par {screenshot.author_id} ·{" "}
                  <time dateTime={screenshot.uploaded_at}>
                    {formatTimestamp(screenshot.uploaded_at)}
                  </time>
                </p>
                <code>{screenshot.sha256}</code>
              </div>
            </li>
          ))}
        </ul>
      ) : null}
    </section>
  );
}
