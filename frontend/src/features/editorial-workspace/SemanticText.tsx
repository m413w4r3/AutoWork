import { Fragment } from "react";

import {
  normalizeEditorialSemanticSpans,
  type EditorialSemanticSpan,
} from "../../api/editorialWorkspace";
import { semanticRoleClass } from "./semanticFormatting";

interface SemanticTextProps {
  text: string | null;
  spans?: readonly EditorialSemanticSpan[] | null;
  styled?: boolean;
}

export function SemanticText({
  text,
  spans,
  styled = true,
}: SemanticTextProps) {
  if (text === null) return null;
  const validSpans = normalizeEditorialSemanticSpans(text, spans);
  if (!styled || validSpans === undefined || validSpans === null) return text;

  return (
    <>
      {validSpans.map((span, index) => {
        const className = semanticRoleClass(span.role);
        return className ? (
          <span className={className} key={`${span.role}-${index}`}>
            {span.text}
          </span>
        ) : (
          <Fragment key={`${span.role}-${index}`}>{span.text}</Fragment>
        );
      })}
    </>
  );
}
