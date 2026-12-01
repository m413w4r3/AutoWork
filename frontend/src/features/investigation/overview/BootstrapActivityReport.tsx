/**
 * Compte rendu borné du lot de lectures VT.
 *
 * Chaque chiffre vient des opérations journalisées côté serveur
 * (`/bootstrap/activity`), jamais d’un état local : un lot interrompu avant
 * l’écriture de son snapshot reste visible opération par opération.
 */

import type {
  BootstrapActivityCountsV1,
  BootstrapActivityV1,
  BootstrapPcapOutcomeCountsV1,
} from "../api/bootstrap";
import { INVOCATION_STATUS_LABELS } from "../samples/samplesLabels";
import { formatTimestamp } from "../tasks/labels";
import { REASON_LABELS, formatCount } from "./overviewPresentation";

interface CountEntry {
  key: keyof BootstrapActivityCountsV1;
  label: string;
}

const OPERATION_COUNTS: readonly CountEntry[] = [
  { key: "succeeded", label: "Réussies" },
  { key: "partial", label: "Partielles" },
  { key: "failed", label: "Échouées" },
  { key: "empty", label: "Vides" },
  { key: "needs_review", label: "À revoir" },
  { key: "unavailable", label: "Indisponibles" },
  { key: "policy_denied", label: "Refusées (politique)" },
  { key: "running", label: "En cours" },
  { key: "pending", label: "En attente" },
];

const IOC_COUNTS: readonly CountEntry[] = [
  { key: "succeeded", label: "Réussis" },
  { key: "partial", label: "Partiels" },
  { key: "failed", label: "Échoués" },
  { key: "empty", label: "Vides" },
  { key: "needs_review", label: "À revoir" },
  { key: "unavailable", label: "Indisponibles" },
  { key: "policy_denied", label: "Refusés (politique)" },
  { key: "running", label: "En cours" },
  { key: "pending", label: "En attente" },
];

const PCAP_OUTCOME_LABELS: readonly {
  key: keyof BootstrapPcapOutcomeCountsV1;
  label: string;
}[] = [
  { key: "no_capture", label: "Aucun PCAP annoncé" },
  { key: "evidence_unavailable", label: "Preuve comportementale indisponible" },
  { key: "capability_disabled", label: "Capacité désactivée" },
  { key: "route_unavailable", label: "Route indisponible" },
  { key: "quota", label: "Quota atteint" },
  { key: "policy_denied", label: "Refus de politique" },
  { key: "fetch_failed", label: "Lecture échouée" },
  { key: "sandbox_not_found", label: "Sandbox introuvable (lecture échouée)" },
  { key: "acquired", label: "Captures acquises et vérifiées" },
];

function activityStatusLine(
  activity: BootstrapActivityV1,
  running: boolean,
  coveredFallback: number,
): string {
  const total = activity.operations_covered || (running ? coveredFallback : 0);
  const recorded = activity.operations_recorded;
  const progress = `${formatCount(recorded)}/${formatCount(
    Math.max(total, recorded),
  )} opérations consignées`;
  if (running) return `Lot en cours : ${progress}`;
  const restante =
    activity.operations_remaining > 0
      ? ` · ${formatCount(activity.operations_remaining)} restante(s)`
      : "";
  switch (activity.batch_state) {
    case "running_or_interrupted":
      return `Lot en cours ou interrompu en cours d’opération : ${progress}${restante}`;
    case "interrupted":
      return `Lot interrompu à ${progress}${restante}`;
    case "completed":
      return activity.latest_snapshot_stopped_reason
        ? `Lot terminé sur un arrêt (${REASON_LABELS[activity.latest_snapshot_stopped_reason]}) · ${progress}${restante}`
        : `Lot terminé · ${progress}${restante}`;
    case "not_started":
      return "Aucune opération journalisée.";
  }
}

function countsSummary(
  counts: BootstrapActivityCountsV1,
  entries: readonly CountEntry[],
): string {
  const parts = entries
    .filter((entry) => counts[entry.key] > 0)
    .map((entry) => `${entry.label} : ${formatCount(counts[entry.key])}`);
  return parts.length === 0 ? "Aucune" : parts.join(" · ");
}

export function BootstrapActivityReport({
  activity,
  running,
  coveredFallback,
  onRefresh,
  refreshing,
}: {
  activity: BootstrapActivityV1;
  running: boolean;
  coveredFallback: number;
  onRefresh: () => void;
  refreshing: boolean;
}) {
  const pcapPhase = activity.pcap_phase;
  const total = activity.operations_covered || (running ? coveredFallback : 0);
  const recorded = activity.operations_recorded;
  const progressMax = Math.max(total, recorded, 1);
  return (
    <section
      aria-labelledby="overview-bootstrap-activity-heading"
      className="workshop-activity"
    >
      <h4 id="overview-bootstrap-activity-heading">Compte rendu du lot VT</h4>
      <p role="status">
        {activityStatusLine(activity, running, coveredFallback)}
      </p>
      {total > 0 || recorded > 0 ? (
        <p>
          <progress
            value={Math.min(recorded, progressMax)}
            max={progressMax}
            aria-label="Opérations consignées"
          />{" "}
          {formatCount(Math.min(recorded, progressMax))} sur{" "}
          {formatCount(progressMax)} opération(s) couverte(s) consignée(s)
        </p>
      ) : null}
      <p>
        Dernière activité consignée :{" "}
        {activity.last_activity_at ? (
          <time dateTime={activity.last_activity_at}>
            {formatTimestamp(activity.last_activity_at)}
          </time>
        ) : (
          "aucune pour l’instant"
        )}
      </p>
      <dl className="workshop-meta">
        <dt>Opérations</dt>
        <dd>{countsSummary(activity.operations, OPERATION_COUNTS)}</dd>
        <dt>IOC ({formatCount(activity.iocs_planned)})</dt>
        <dd>{countsSummary(activity.iocs, IOC_COUNTS)}</dd>
      </dl>
      {pcapPhase ? (
        <section aria-label="Phase de récupération des PCAP">
          <h5>Phase PCAP VirusTotal</h5>
          <p>
            Descripteurs présents : {formatCount(pcapPhase.present)} · sandboxes
            éligibles : {formatCount(pcapPhase.eligible)} · lectures planifiées :{" "}
            {formatCount(pcapPhase.planned)} · lectures traitées :{" "}
            {formatCount(pcapPhase.processed)}
          </p>
          <p>
            <code>has_pcap=true</code> indique qu’une capture est annoncée dans
            le rapport comportemental. Une acquisition est comptée après la
            lecture, la vérification des empreintes et la mise en quarantaine.
          </p>
          <p>
            {PCAP_OUTCOME_LABELS
              .map(
                (entry) =>
                  `${entry.label} : ${formatCount(pcapPhase.outcomes[entry.key])}`,
              )
              .join(" · ")}
          </p>
          {pcapPhase.limitations.length > 0 ? (
            <ul aria-label="Limites de la phase PCAP">
              {pcapPhase.limitations.map((limitation) => (
                <li key={limitation}>{limitation}</li>
              ))}
            </ul>
          ) : null}
        </section>
      ) : null}
      {activity.attention.length > 0 ? (
        <section aria-label="Opérations à revoir">
          <h5>Opérations à revoir</h5>
          <ul>
            {activity.attention.map((item) => (
              <li key={item.operation_key}>
                {INVOCATION_STATUS_LABELS[item.status]} ·{" "}
                <code>{item.tool_name}</code>
                {item.ioc_id ? ` · ${item.ioc_id}` : ""} ·{" "}
                <time dateTime={item.updated_at}>
                  {formatTimestamp(item.updated_at)}
                </time>
              </li>
            ))}
          </ul>
        </section>
      ) : null}
      {activity.limitations.length > 0 ? (
        <ul aria-label="Limites du compte rendu">
          {activity.limitations.map((limitation) => (
            <li key={limitation}>{limitation}</li>
          ))}
        </ul>
      ) : null}
      <button
        type="button"
        className="button button--secondary"
        onClick={onRefresh}
        disabled={refreshing}
      >
        Actualiser le compte rendu
      </button>
    </section>
  );
}
