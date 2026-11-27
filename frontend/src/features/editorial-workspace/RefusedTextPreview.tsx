import { Fragment } from "react";
import type { ReactNode } from "react";
import { refusalTextRanges } from "./refusedTextPreviewUtils";
import type { RefusalTextEntry } from "./refusedTextPreviewUtils";

export function RefusedTextPreview({
  text,
  entries,
  ariaLabel,
}: {
  text: string;
  entries: readonly RefusalTextEntry[];
  ariaLabel: string;
}) {
  const ranges = refusalTextRanges(text, entries);
  const content: ReactNode[] = [];
  let cursor = 0;
  ranges.forEach((range, index) => {
    if (range.start > cursor) {
      content.push(
        <Fragment key={`text-${index}`}>
          {text.slice(cursor, range.start)}
        </Fragment>,
      );
    }
    content.push(
      <mark key={`mark-${index}`} aria-label="non étayée">
        {text.slice(range.start, range.end)}
      </mark>,
    );
    cursor = range.end;
  });
  content.push(<Fragment key="text-end">{text.slice(cursor)}</Fragment>);

  return <pre aria-label={ariaLabel}>{content}</pre>;
}
