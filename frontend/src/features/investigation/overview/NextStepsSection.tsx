/** Ordered human actions required before the investigation can progress. */

import { NEXT_STEP_STATE_LABELS, type NextStep } from "./overviewPresentation";

export function NextStepsSection({ steps }: { steps: readonly NextStep[] }) {
  return (
    <section className="job-card" aria-labelledby="overview-next-steps-heading">
      <h2 id="overview-next-steps-heading">Prochaines étapes de l’atelier</h2>
      <p>
        Rien ne s’exécute automatiquement : chaque étape ci-dessous demande une
        action humaine.
      </p>
      <ol>
        {steps.map((step) => (
          <li key={step.key}>
            <strong>{step.label}</strong> —{" "}
            <span>{NEXT_STEP_STATE_LABELS[step.state]}</span>.
            <p>{step.detail}</p>
          </li>
        ))}
      </ol>
    </section>
  );
}
