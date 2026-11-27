export interface RefusalTextEntry {
  value: string;
  start?: number | null;
  end?: number | null;
}

interface TextRange {
  start: number;
  end: number;
}

export function refusalTextRanges(
  text: string,
  entries: readonly RefusalTextEntry[],
): TextRange[] {
  const ranges: TextRange[] = [];
  for (const entry of entries) {
    if (
      entry.start !== undefined &&
      entry.start !== null &&
      entry.end !== undefined &&
      entry.end !== null &&
      entry.start <= entry.end &&
      text.slice(entry.start, entry.end) === entry.value
    ) {
      ranges.push({ start: entry.start, end: entry.end });
      continue;
    }

    let nextIndex = 0;
    while (nextIndex <= text.length - entry.value.length) {
      const start = text.indexOf(entry.value, nextIndex);
      if (start < 0) break;
      ranges.push({ start, end: start + entry.value.length });
      nextIndex = start + entry.value.length;
    }
  }

  const uniqueRanges = new Map(
    ranges.map((range) => [`${range.start}:${range.end}`, range]),
  );
  const sortedRanges = [...uniqueRanges.values()].sort(
    (left, right) => left.start - right.start || left.end - right.end,
  );
  return sortedRanges.reduce<TextRange[]>((merged, range) => {
    const previous = merged[merged.length - 1];
    if (previous && range.start < previous.end) {
      previous.end = Math.max(previous.end, range.end);
    } else {
      merged.push({ ...range });
    }
    return merged;
  }, []);
}

export function removeRefusedTextEntries(
  text: string,
  entries: readonly RefusalTextEntry[],
): string {
  let cursor = 0;
  let result = "";
  for (const range of refusalTextRanges(text, entries)) {
    result += text.slice(cursor, range.start);
    cursor = range.end;
  }
  return result + text.slice(cursor);
}
