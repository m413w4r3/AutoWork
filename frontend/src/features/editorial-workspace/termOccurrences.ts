export interface TermOccurrenceSpan {
  start: number;
  end: number;
}

/**
 * Finds case-sensitive literal occurrences, including overlaps. Scanning moves
 * one Unicode code point after each candidate, matching the backend ordinal
 * convention. Offsets are JavaScript string offsets for local span mapping.
 */
export function termOccurrenceSpans(
  text: string,
  term: string,
): TermOccurrenceSpan[] {
  if (!text || !term) return [];

  const spans: TermOccurrenceSpan[] = [];
  for (
    let start = 0;
    start <= text.length - term.length;
    start = nextCodePointOffset(text, start)
  ) {
    const end = start + term.length;
    if (text.startsWith(term, start) && isCodePointBoundary(text, end)) {
      spans.push({ start, end });
    }
  }
  return spans;
}

function nextCodePointOffset(text: string, offset: number): number {
  const codePoint = text.codePointAt(offset);
  return offset + (codePoint !== undefined && codePoint > 0xffff ? 2 : 1);
}

function isCodePointBoundary(text: string, offset: number): boolean {
  if (offset <= 0 || offset >= text.length) return true;
  const previous = text.charCodeAt(offset - 1);
  const current = text.charCodeAt(offset);
  return !(
    previous >= 0xd800 &&
    previous <= 0xdbff &&
    current >= 0xdc00 &&
    current <= 0xdfff
  );
}
