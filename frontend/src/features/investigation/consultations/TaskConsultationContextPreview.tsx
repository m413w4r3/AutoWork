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
    <section aria-label="Aperçu du contexte de tâche" aria-busy={isPending}>
      <h4>Aperçu du contexte de tâche</h4>
      {isPending && preview === undefined ? (
        <p role="status">Préparation de l’aperçu…</p>
      ) : null}
      {errorCode !== undefined ? (
        <p role="status">
          Aperçu indisponible ({errorCode}) ; l’envoi reste possible et conserve
          ses contrôles habituels.
        </p>
      ) : null}
      {preview !== undefined ? (
        <>
          <p>
            SHA-256 du contexte tâche :{" "}
            {preview.task_context_sha256 === null ? (
              "indisponible"
            ) : (
              <code>{preview.task_context_sha256}</code>
            )}
          </p>
          <p>
            Ce hash couvre le complément de contexte tâche assaini. Le dossier
            Bridge complet, y compris les observations VT et les décisions de
            divulgation, est préparé séparément par le service advisor.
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
        </>
      ) : null}
    </section>
  );
}
