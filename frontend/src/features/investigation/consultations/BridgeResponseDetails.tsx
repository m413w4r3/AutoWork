/**
 * Read-only display of one stored Bridge answer (M25-F8).
 *
 * The analyst must be able to read what Bridge answered before acting on it.
 * The answer is fetched lazily through `GET …/consultations/{id}/response`,
 * rendered as plain React text (no HTML, no Markdown execution) and always
 * labelled as non-evidence advice. Truncated projections say so and keep the
 * SHA-256 of the complete stored response.
 */

import { useState } from "react";

import { toWorkshopApiError } from "../api/client";
import {
  useConsultationResponse,
  type ConsultationResponseSectionV1,
} from "../api/plans";
import { formatTimestamp } from "../tasks/labels";

const ADVISORY_NOTICE =
  "Avis Bridge — non probant ; le texte n’est pas une preuve";

function responseErrorText(error: unknown): string {
  switch (toWorkshopApiError(error).code) {
    case "consultation_response_unreadable":
      return "Réponse illisible : Bridge n’a pas laissé de texte lisible.";
    case "consultation_response_unavailable":
      return "Réponse non disponible : aucune réponse exploitable n’est enregistrée.";
    case "consultation_not_found":
      return "Réponse non disponible : cette consultation est introuvable.";
    case "network_error":
      return "La réponse Bridge est indisponible (échec réseau).";
    default:
      return "La réponse Bridge n’a pas pu être chargée.";
  }
}

function SectionList({
  title,
  sections,
}: {
  title: string;
  sections: ConsultationResponseSectionV1[];
}) {
  if (sections.length === 0) return null;
  return (
    <section className="m24-bridge-response__section">
      <h4>{title}</h4>
      {sections.map((section, index) => (
        <div key={`${section.heading}-${index}`}>
          {section.heading === "" ? null : <h5>{section.heading}</h5>}
          <p className="m24-bridge-response__prose">{section.text}</p>
        </div>
      ))}
    </section>
  );
}

function TextList({ title, items }: { title: string; items: string[] }) {
  if (items.length === 0) return null;
  return (
    <section className="m24-bridge-response__section">
      <h4>{title}</h4>
      <ul>
        {items.map((item, index) => (
          <li key={`${index}-${item}`}>{item}</li>
        ))}
      </ul>
    </section>
  );
}

function ResponseBody({
  investigationId,
  invocationId,
}: {
  investigationId: string;
  invocationId: string;
}) {
  const response = useConsultationResponse(investigationId, invocationId);
  if (response.isPending) {
    return <p role="status">Chargement de la réponse Bridge…</p>;
  }
  if (response.isError) {
    return (
      <p role="alert" className="error-message">
        {responseErrorText(response.error)}
      </p>
    );
  }
  const data = response.data;
  const hasStructuredContent =
    data.summary !== null ||
    data.advisory_sections.length > 0 ||
    data.critique_sections.length > 0 ||
    data.action_items.length > 0 ||
    data.limitations.length > 0 ||
    data.contributions.length > 0;
  const responseDate =
    data.response_observed_at === null
      ? formatTimestamp(data.created_at)
      : formatTimestamp(data.response_observed_at);
  return (
    <div className="m24-bridge-response__body">
      <p className="m24-bridge-response__notice">
        <strong>{ADVISORY_NOTICE}</strong>
      </p>
      <p className="m24-muted">
        Réponse du {responseDate} · SHA-256 de la sortie :{" "}
        {data.output_sha256 === null ? (
          "non enregistré"
        ) : (
          <code>{data.output_sha256}</code>
        )}
      </p>
      {data.summary === null ? null : (
        <section className="m24-bridge-response__section">
          <h4>Résumé</h4>
          <p className="m24-bridge-response__prose">{data.summary}</p>
        </section>
      )}
      <SectionList title="Sections d’avis" sections={data.advisory_sections} />
      <SectionList
        title="Sections de critique"
        sections={data.critique_sections}
      />
      <TextList title="Actions proposées" items={data.action_items} />
      <TextList title="Limites" items={data.limitations} />
      <TextList title="Contributions retenues" items={data.contributions} />
      {hasStructuredContent ? (
        <details className="m24-bridge-response__raw">
          <summary>Texte intégral de la réponse</summary>
          <pre className="m24-bridge-response__text">{data.text}</pre>
        </details>
      ) : (
        <pre className="m24-bridge-response__text">{data.text}</pre>
      )}
      {data.text_truncated ? (
        <p className="m24-warning">
          Texte tronqué à 64 Kio ; le SHA-256 référence la réponse complète.
        </p>
      ) : null}
      {data.elements_truncated ? (
        <p className="m24-warning">
          Les éléments extraits ont été tronqués ; le texte et le SHA-256
          restent la référence.
        </p>
      ) : null}
      {data.usable ? null : (
        <p className="m24-warning">
          Avis lisible mais non exploitable : il reste consultatif et non
          probant.
        </p>
      )}
    </div>
  );
}

export interface BridgeResponseDetailsProps {
  investigationId: string;
  invocationId: string;
  label?: string;
}

export function BridgeResponseDetails({
  investigationId,
  invocationId,
  label = "Lire la réponse",
}: BridgeResponseDetailsProps) {
  const [open, setOpen] = useState(false);
  return (
    <details
      className="m24-bridge-response"
      onToggle={(event) => setOpen(event.currentTarget.open)}
    >
      <summary>{label}</summary>
      {open ? (
        <ResponseBody
          investigationId={investigationId}
          invocationId={invocationId}
        />
      ) : null}
    </details>
  );
}
