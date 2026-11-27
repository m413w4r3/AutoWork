/**
 * Vue d’ensemble — inventaire IOC et snapshot de bootstrap.
 *
 * Les lectures sont bornées : l’inventaire complet et le snapshot restent
 * canoniques côté serveur, l’écran n’en affiche qu’un extrait daté avec les
 * limites déclarées par l’API. Le lancement du lot de lectures VT exige un
 * plan READY (enveloppe G2 approuvée), une confirmation explicite et une clé
 * d’idempotence générée par le client.
 */

import { useRef, useState } from "react";
import type { FormEvent } from "react";

import { toWorkshopApiError } from "../api/client";
import {
  useBootstrapInventory,
  useBootstrapPlan,
  useBootstrapSnapshot,
  useRunBootstrap,
  type BootstrapIocV1,
  type BootstrapPlanV1,
  type BootstrapSnapshotIocV1,
  type BootstrapSnapshotV1,
  type IOCInventoryV1,
} from "../api/bootstrap";
import {
  WorkshopLoadingState,
  WorkshopPartialState,
  WorkshopStateBanner,
  WorkshopTypedErrorState,
} from "../shell/WorkshopStates";
import {
  DOWNLOAD_STATUS_LABELS,
  INVOCATION_STATUS_LABELS,
  labelOf,
} from "../samples/samplesLabels";
import {
  COVERAGE_KIND_LABELS,
  HASH_TYPE_LABELS,
  IOC_KIND_LABELS,
  PLAN_STATE_LABELS,
  REASON_LABELS,
  bounded,
  bootstrapRunBlockedReason,
  formatCount,
  redactTechnicalIdentifiers,
} from "./overviewPresentation";

const MAX_ROWS = 10;
const MAX_LIMITATIONS = 10;

export function BootstrapSection({
  investigationId,
}: {
  investigationId: string;
}) {
  const inventoryQuery = useBootstrapInventory(investigationId);
  const planQuery = useBootstrapPlan(investigationId);
  const snapshotQuery = useBootstrapSnapshot(investigationId);

  return (
    <section
      className="job-card workshop-bootstrap"
      aria-labelledby="overview-bootstrap-heading"
    >
      <h2 id="overview-bootstrap-heading">Bootstrap et inventaire IOC</h2>
      <InventoryPanel query={inventoryQuery} />
      <BootstrapRunPanel
        investigationId={investigationId}
        planQuery={planQuery}
      />
      <SnapshotPanel query={snapshotQuery} />
    </section>
  );
}

function BootstrapRunPanel({
  investigationId,
  planQuery,
}: {
  investigationId: string;
  planQuery: ReturnType<typeof useBootstrapPlan>;
}) {
  const run = useRunBootstrap(investigationId);
  const [confirming, setConfirming] = useState(false);
  const [confirmed, setConfirmed] = useState(false);
  const submittingRef = useRef(false);

  const plan = planQuery.data ?? null;
  const planError = planQuery.isError
    ? toWorkshopApiError(planQuery.error)
    : null;
  const runError = run.error ? toWorkshopApiError(run.error) : null;
  const blockedReason = plan === null ? null : bootstrapRunBlockedReason(plan);
  // Le plan marque `pending` (raison `pending`) les seules opérations
  // autorisées par l’enveloppe approuvée et couvertes par son budget.
  const coveredOperations =
    plan === null
      ? 0
      : plan.operations.filter(
          (operation) =>
            operation.status === "pending" && operation.reason === "pending",
        ).length;
  const canStart =
    plan !== null && !planError && blockedReason === null && !run.isPending;
  const canConfirm = canStart && confirmed;

  const openConfirmation = () => {
    run.reset();
    setConfirmed(false);
    setConfirming(true);
  };

  const closeConfirmation = () => {
    if (run.isPending) return;
    setConfirming(false);
    setConfirmed(false);
  };

  const submit = async (event: FormEvent<HTMLFormElement>) => {
    event.preventDefault();
    if (submittingRef.current || !canConfirm) return;
    submittingRef.current = true;
    try {
      await run.mutateAsync();
      setConfirming(false);
      setConfirmed(false);
    } catch {
      // L’erreur typée est rendue depuis `run.error`.
    } finally {
      submittingRef.current = false;
    }
  };

  return (
    <section aria-labelledby="overview-bootstrap-run-heading">
      <h3 id="overview-bootstrap-run-heading">Lot de lectures VT</h3>
      {planQuery.isPending ? (
        <WorkshopLoadingState label="Chargement du plan de bootstrap…" />
      ) : planError ? (
        <WorkshopTypedErrorState
          error={planError}
          title="Plan de bootstrap indisponible"
          onRetry={() => void planQuery.refetch()}
          retryLabel="Recharger le plan"
        />
      ) : plan ? (
        <>
          <dl className="workshop-meta">
            <dt>État du plan</dt>
            <dd>{PLAN_STATE_LABELS[plan.state]}</dd>
            <dt>Opérations couvertes</dt>
            <dd>
              {formatCount(coveredOperations)} sur{" "}
              {formatCount(plan.limits.operations_planned)} planifiée(s)
              {plan.limits.operations_truncated ? " · plan tronqué" : ""}
            </dd>
            <dt>Budget restant</dt>
            <dd>{runBudgetSummary(plan)}</dd>
          </dl>

          {confirming ? (
            <form
              className="workshop-approval-form"
              onSubmit={(event) => void submit(event)}
            >
              <p role="note">
                Le lot effectue des lectures et téléchargements VirusTotal
                réels, dans les limites de l’enveloppe G2 approuvée. Opérations
                couvertes : {formatCount(coveredOperations)} sur{" "}
                {formatCount(plan.limits.operations_planned)} planifiée(s) ·{" "}
                {runBudgetSummary(plan)}. Aucun résultat n’est simulé.
              </p>
              <label className="workshop-approval-form__confirm">
                <input
                  type="checkbox"
                  checked={confirmed}
                  onChange={(event) =>
                    setConfirmed(event.currentTarget.checked)
                  }
                />
                <span>
                  Je confirme lancer le lot de lectures VT dans les limites de
                  l’enveloppe G2.
                </span>
              </label>
              <div>
                <button
                  type="submit"
                  className="button button--secondary"
                  disabled={!canConfirm}
                >
                  {run.isPending
                    ? "Lancement en cours…"
                    : "Confirmer le lancement"}
                </button>{" "}
                <button
                  type="button"
                  className="button button--secondary"
                  disabled={run.isPending}
                  onClick={closeConfirmation}
                >
                  Annuler
                </button>
              </div>
            </form>
          ) : (
            <>
              {blockedReason !== null ? (
                <p role="note">{blockedReason}</p>
              ) : (
                <p role="note">
                  Le lot n’est exécuté que sur un plan prêt ; il consomme les
                  budgets VT et téléchargements restants affichés.
                </p>
              )}
              <button
                type="button"
                className="button button--secondary"
                disabled={!canStart}
                onClick={openConfirmation}
              >
                Lancer le lot de lectures VT
              </button>
            </>
          )}

          {runError ? (
            <WorkshopTypedErrorState
              error={runError}
              title="Lot de lectures VT refusé"
            />
          ) : null}

          {run.isSuccess ? (
            <WorkshopStateBanner
              tone="success"
              title="Lot de lectures VT exécuté"
              live
            >
              <p>
                Le snapshot bootstrap a été enregistré ; les lectures et
                téléchargements sont consignés avec leurs preuves dans le
                snapshot ci-dessous.
              </p>
            </WorkshopStateBanner>
          ) : null}
        </>
      ) : null}
    </section>
  );
}

function runBudgetSummary(plan: BootstrapPlanV1): string {
  const units =
    plan.budget.vt_units_remaining === null
      ? "unités VT illimitées"
      : `${formatCount(plan.budget.vt_units_remaining)} unité(s) VT restante(s)`;
  const downloads =
    plan.budget.downloads_remaining === null
      ? "téléchargements illimités"
      : `${formatCount(plan.budget.downloads_remaining)} téléchargement(s) restant(s)`;
  return `${units} · ${downloads}`;
}

function InventoryPanel({
  query,
}: {
  query: ReturnType<typeof useBootstrapInventory>;
}) {
  if (query.isPending)
    return <WorkshopLoadingState label="Chargement de l’inventaire IOC…" />;
  if (query.isError)
    return (
      <WorkshopTypedErrorState
        error={toWorkshopApiError(query.error)}
        title="Inventaire IOC indisponible"
        onRetry={() => void query.refetch()}
      />
    );
  if (!query.data) return null;
  return <InventoryDetails inventory={query.data} />;
}

function InventoryDetails({ inventory }: { inventory: IOCInventoryV1 }) {
  const seeds = bounded(inventory.seeds, MAX_ROWS);
  const discovered = bounded(inventory.discovered, MAX_ROWS);
  return (
    <section aria-labelledby="overview-inventory-heading">
      <h3 id="overview-inventory-heading">Inventaire IOC</h3>
      <dl className="workshop-meta">
        <dt>Généré le</dt>
        <dd>
          <time dateTime={inventory.generated_at}>
            {inventory.generated_at}
          </time>
        </dd>
        <dt>IOC collectés</dt>
        <dd>
          {formatCount(inventory.seeds.length + inventory.discovered.length)} ·{" "}
          {formatCount(inventory.seeds.length)} graine(s),{" "}
          {formatCount(inventory.discovered.length)} découvert(s)
        </dd>
        <dt>Limites</dt>
        <dd>
          {formatCount(inventory.limits.iocs_considered)} IOC considérés sur{" "}
          {formatCount(inventory.limits.max_iocs)} ·{" "}
          {inventory.limits.truncated
            ? "inventaire tronqué"
            : "inventaire complet"}
        </dd>
      </dl>
      <InventoryIocList
        title={`Graines (${formatCount(inventory.seeds.length)})`}
        items={seeds.visible}
        hidden={seeds.hidden}
      />
      <InventoryIocList
        title={`Découverts (${formatCount(inventory.discovered.length)})`}
        items={discovered.visible}
        hidden={discovered.hidden}
      />
      <Limitations items={inventory.limitations} />
    </section>
  );
}

function InventoryIocList({
  title,
  items,
  hidden,
}: {
  title: string;
  items: readonly BootstrapIocV1[];
  hidden: number;
}) {
  if (items.length === 0) {
    return (
      <section aria-label={title}>
        <h4>{title}</h4>
        <p>Aucun IOC dans cette catégorie.</p>
      </section>
    );
  }
  return (
    <section aria-label={title}>
      <h4>{title}</h4>
      <ul>
        {items.map((ioc) => (
          <li key={ioc.ioc_id}>
            <p>
              {IOC_KIND_LABELS[ioc.kind]} ·{" "}
              <code>{displayIocValue(ioc.value)}</code> ·{" "}
              {ioc.origin === "seed" ? "graine" : "découvert"}
              {ioc.hash_type
                ? ` · type ${HASH_TYPE_LABELS[ioc.hash_type]}`
                : ""}
            </p>
            <p>
              {formatCount(ioc.associations.length)} association(s) ·{" "}
              {formatCount(ioc.quarantined.length)} quarantaine(s) ·{" "}
              {formatCount(ioc.hashes.length)} hash alias ·{" "}
              {formatCount(ioc.sources.length)} source(s) ·{" "}
              {formatCount(ioc.claims.length)} affirmation(s)
            </p>
          </li>
        ))}
      </ul>
      {hidden > 0 ? (
        <p role="note">
          {formatCount(hidden)} autre(s) IOC non affiché(s) dans cette vue
          bornée ; l’inventaire canonique reste complet côté serveur.
        </p>
      ) : null}
    </section>
  );
}

function SnapshotPanel({
  query,
}: {
  query: ReturnType<typeof useBootstrapSnapshot>;
}) {
  if (query.isPending)
    return <WorkshopLoadingState label="Chargement du snapshot bootstrap…" />;
  if (query.isError) {
    const error = toWorkshopApiError(query.error);
    if (error.code === "bootstrap_snapshot_not_found") {
      return (
        <WorkshopStateBanner tone="info" title="Aucun snapshot bootstrap">
          <p>
            Le lot de lectures VT bornées n’a pas encore été exécuté pour cette
            enquête. Aucun résultat n’est simulé.
          </p>
        </WorkshopStateBanner>
      );
    }
    return (
      <WorkshopTypedErrorState
        error={error}
        title="Snapshot bootstrap indisponible"
        onRetry={() => void query.refetch()}
      />
    );
  }
  if (!query.data) return null;
  return <SnapshotDetails snapshot={query.data} />;
}

function SnapshotDetails({ snapshot }: { snapshot: BootstrapSnapshotV1 }) {
  const iocs = bounded(snapshot.iocs, MAX_ROWS);
  const coverage = bounded(snapshot.coverage, MAX_ROWS);
  return (
    <section aria-labelledby="overview-snapshot-heading">
      <h3 id="overview-snapshot-heading">Snapshot bootstrap</h3>
      <dl className="workshop-meta">
        <dt>Généré le</dt>
        <dd>
          <time dateTime={snapshot.generated_at}>{snapshot.generated_at}</time>
        </dd>
        <dt>État du plan</dt>
        <dd>{PLAN_STATE_LABELS[snapshot.plan_state]}</dd>
        <dt>Enveloppe G2 au moment du snapshot</dt>
        <dd>
          {snapshot.envelope_version === null
            ? "Aucune version enregistrée dans ce snapshot"
            : `Version ${snapshot.envelope_version}`}
        </dd>
        <dt>Limites</dt>
        <dd>
          {formatCount(snapshot.limits.iocs_included)} IOC inclus sur{" "}
          {formatCount(snapshot.limits.max_iocs)} ·{" "}
          {formatCount(snapshot.limits.operations_recorded)} opérations sur{" "}
          {formatCount(snapshot.limits.max_operations)}
          {snapshot.limits.inventory_truncated ||
          snapshot.limits.operations_truncated
            ? " · snapshot tronqué"
            : " · snapshot complet"}
        </dd>
        {snapshot.limits.stopped_reason ? (
          <>
            <dt>Arrêt</dt>
            <dd>{REASON_LABELS[snapshot.limits.stopped_reason]}</dd>
          </>
        ) : null}
      </dl>

      <section aria-labelledby="overview-snapshot-iocs-heading">
        <h4 id="overview-snapshot-iocs-heading">
          IOC traités ({formatCount(snapshot.iocs.length)})
        </h4>
        {snapshot.iocs.length === 0 ? (
          <p>Aucun IOC n’a été traité dans ce snapshot.</p>
        ) : (
          <ul>
            {iocs.visible.map((ioc) => (
              <SnapshotIoc key={ioc.ioc_id} ioc={ioc} />
            ))}
          </ul>
        )}
        {iocs.hidden > 0 ? (
          <p role="note">
            {formatCount(iocs.hidden)} autre(s) IOC non affiché(s) dans cette
            vue bornée.
          </p>
        ) : null}
      </section>

      <section aria-labelledby="overview-snapshot-coverage-heading">
        <h4 id="overview-snapshot-coverage-heading">Couverture déclarée</h4>
        {snapshot.coverage.length === 0 ? (
          <p>Aucune limite de couverture n’est déclarée.</p>
        ) : (
          <ul>
            {coverage.visible.map((entry) => (
              <li key={`${entry.kind}-${entry.target}`}>
                <strong>
                  {COVERAGE_KIND_LABELS[entry.kind]}
                  {entry.blocking ? " · bloquant" : ""}
                </strong>{" "}
                — {redactTechnicalIdentifiers(entry.target)} :{" "}
                {redactTechnicalIdentifiers(entry.detail)}
              </li>
            ))}
          </ul>
        )}
        {coverage.hidden > 0 ? (
          <p role="note">
            {formatCount(coverage.hidden)} autre(s) entrée(s) de couverture non
            affichée(s).
          </p>
        ) : null}
      </section>

      {snapshot.limitations.length > 0 ? (
        <Limitations items={snapshot.limitations} />
      ) : null}
      {snapshot.limits.stopped_reason === "partial" ? (
        <WorkshopPartialState reason="Le lot de bootstrap s’est arrêté sur un résultat partiel ; les opérations enregistrées restent visibles." />
      ) : null}
    </section>
  );
}

function SnapshotIoc({ ioc }: { ioc: BootstrapSnapshotIocV1 }) {
  return (
    <li>
      <p>
        {IOC_KIND_LABELS[ioc.kind]} · <code>{displayIocValue(ioc.value)}</code>{" "}
        · {ioc.origin === "seed" ? "graine" : "découvert"}
      </p>
      <p>
        Statut {INVOCATION_STATUS_LABELS[ioc.status]}
        {ioc.reason ? ` · ${REASON_LABELS[ioc.reason]}` : ""} ·{" "}
        {formatCount(ioc.operations.length)} opération(s) ·{" "}
        {formatCount(ioc.association_ids.length)} association(s)
        {ioc.download
          ? ` · téléchargement ${labelOf(
              DOWNLOAD_STATUS_LABELS,
              ioc.download.status,
            )}`
          : ""}
      </p>
    </li>
  );
}

function displayIocValue(value: string): string {
  if (
    /^[0-9a-f]{8}-[0-9a-f]{4}-[1-8][0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$/i.test(
      value,
    ) ||
    /^(?:[0-9a-f]{32}|[0-9a-f]{40}|[0-9a-f]{64})$/i.test(value)
  )
    return "valeur technique masquée";
  return redactTechnicalIdentifiers(value);
}

function Limitations({ items }: { items: readonly string[] }) {
  if (items.length === 0) return null;
  const { visible, hidden } = bounded(items, MAX_LIMITATIONS);
  return (
    <section aria-label="Limites déclarées">
      <h4>Limites déclarées</h4>
      <ul>
        {visible.map((limitation) => (
          <li key={limitation}>{redactTechnicalIdentifiers(limitation)}</li>
        ))}
      </ul>
      {hidden > 0 ? (
        <p role="note">
          {formatCount(hidden)} autre(s) limite(s) non affichée(s).
        </p>
      ) : null}
    </section>
  );
}
