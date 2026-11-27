import type { EditorialHumanOverrideLiteral } from "../../api/editorialWorkspace";

export function EditorialHumanOverrideSummary({
  reason,
  literals,
}: {
  reason: string;
  literals: EditorialHumanOverrideLiteral[];
}) {
  return (
    <section
      className="editorial-human-override"
      aria-label="Dérogation humaine"
    >
      <span className="editorial-human-override__badge">
        Dérogation humaine
      </span>
      <p>
        <strong>Motif : </strong>
        {reason}
      </p>
      <p>
        <strong>Valeurs exactes :</strong>
      </p>
      <ul>
        {literals.map((literal, index) => (
          <li key={`${literal.kind}:${literal.value}:${index}`}>
            <code>{literal.value}</code> <span>({literal.kind})</span>
          </li>
        ))}
      </ul>
    </section>
  );
}
