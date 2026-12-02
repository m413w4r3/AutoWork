import type { TaskConsultationContextPreviewV1 } from "../api/taskConsultations";

const CATEGORY_LABELS: Record<string, string> = {
  claim_refs: "Références de claims",
  evidence_refs: "Observations et preuves",
  sample_refs: "Références d’échantillons",
  expected_outputs: "Sorties attendues",
  result_refs: "Références de résultats",
  human_contributions: "Contributions humaines",
  previous_consultation: "Consultation précédente",
  editorial_anchor: "Ancre éditoriale",
};

export interface TaskConsultationContextPreviewProps {
  preview: TaskConsultationContextPreviewV1 | undefined;
  isPending: boolean;
  errorCode?: string;
}

export function TaskConsultationContextPreview({
  preview,
  isPending,
  errorCode,
}: TaskConsultationContextPreviewProps) {
  return (
    <section aria-label="Aperçu du dossier Bridge" aria-busy={isPending}>
      <h4>Aperçu du dossier Bridge</h4>
      {isPending && preview === undefined ? (
        <p role="status">Préparation de l’aperçu…</p>
      ) : null}
      {errorCode !== undefined ? (
        <p role="status">
          Aperçu indisponible ({errorCode}) ; l’envoi est désactivé jusqu’à un
          aperçu valide.
        </p>
      ) : null}
      {preview !== undefined ? (
        <>
          {preview.status !== "ready" ? (
            <p role="status">
              {preview.status === "blocked"
                ? "Envoi bloqué par les contrôles de divulgation ou de preuve."
                : "Dossier indisponible ; l’envoi reste désactivé."}
              {preview.blocking_reason === null
                ? ""
                : ` (${preview.blocking_reason})`}
            </p>
          ) : null}
          <p>
            SHA-256 du dossier Bridge final :{" "}
            {preview.dossier_sha256 === null ? (
              "indisponible"
            ) : (
              <code>{preview.dossier_sha256}</code>
            )}
          </p>
          <p>
            SHA-256 du complément de contexte tâche :{" "}
            {preview.task_context_sha256 === null ? (
              "indisponible"
            ) : (
              <code>{preview.task_context_sha256}</code>
            )}
          </p>
          <p>
            L’envoi reconstruit le dossier et vérifie ce hash avant tout appel à
            Bridge. Si le dossier a changé, la demande est refusée.
          </p>
          {preview.included.length > 0 ? (
            <div>
              <h5>Éléments du contexte tâche</h5>
              <ul>
                {preview.included.map((group) => (
                  <li key={group.category}>
                    <strong>
                      {CATEGORY_LABELS[group.category] ?? group.category}
                    </strong>
                    {": "}
                    {group.count} inclus
                    {group.identifiers_masked > 0 ? (
                      <>
                        {" · "}
                        {group.identifiers_masked} identifiant(s) masqué(s)
                      </>
                    ) : null}
                    {group.references.length > 0 ? (
                      <ul>
                        {group.references.map((reference, index) => (
                          <li key={`${group.category}-${index}`}>
                            {reference.identifier === null ? null : (
                              <code>{reference.identifier}</code>
                            )}
                            {reference.sha256 === null ? null : (
                              <>
                                {reference.identifier === null ? null : " · "}
                                SHA-256 <code>{reference.sha256}</code>
                              </>
                            )}
                          </li>
                        ))}
                      </ul>
                    ) : null}
                  </li>
                ))}
              </ul>
            </div>
          ) : (
            <p>Aucun élément de référence dans le contexte tâche.</p>
          )}
          {preview.omitted.length > 0 ? (
            <div>
              <h5>Éléments omis du contexte tâche</h5>
              <ul>
                {preview.omitted.map((item, index) => (
                  <li key={`${item.field}-${item.reason_code}-${index}`}>
                    {item.field} · {item.count} · {item.reason_code} —{" "}
                    {item.reason}
                  </li>
                ))}
              </ul>
            </div>
          ) : (
            <p>
              Aucune omission de sanitation signalée pour le contexte tâche.
            </p>
          )}
          {preview.dossier_included.length > 0 ? (
            <div>
              <h5>Références VT et observations incluses dans le dossier</h5>
              <ul>
                {preview.dossier_included.map((reference) => (
                  <li key={`${reference.identifier}-${reference.sha256 ?? ""}`}>
                    <code>{reference.identifier}</code>
                    {reference.sha256 === null ? null : (
                      <>
                        {" · SHA-256 "}
                        <code>{reference.sha256}</code>
                      </>
                    )}
                    {reference.alias === null ? null : (
                      <> · alias Bridge <code>{reference.alias}</code></>
                    )}
                  </li>
                ))}
              </ul>
            </div>
          ) : (
            <p>Aucune référence VT ou observation n’est incluse dans le dossier.</p>
          )}
          {preview.dossier_omitted.length > 0 ? (
            <div>
              <h5>Références VT et observations omises</h5>
              <ul>
                {preview.dossier_omitted.map((item, index) => (
                  <li
                    key={`${item.identifier ?? "dossier"}-${item.reason_code}-${index}`}
                  >
                    {item.identifier === null ? null : (
                      <>
                        <code>{item.identifier}</code>
                        {item.sha256 === null ? null : (
                          <>
                            {" · SHA-256 "}
                            <code>{item.sha256}</code>
                          </>
                        )}
                        {" · "}
                      </>
                    )}
                    {item.count} · {item.reason_code} — {item.reason}
                  </li>
                ))}
              </ul>
            </div>
          ) : (
            <p>Aucune omission VT ou observation n’est signalée.</p>
          )}
        </>
      ) : null}
    </section>
  );
}
