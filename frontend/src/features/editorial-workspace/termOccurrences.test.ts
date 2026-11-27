import { describe, expect, it } from "vitest";

import { termOccurrenceSpans } from "./termOccurrences";

describe("termOccurrenceSpans", () => {
  it("counts overlapping matches from left to right", () => {
    expect(termOccurrenceSpans("ababa", "aba")).toEqual([
      { start: 0, end: 3 },
      { start: 2, end: 5 },
    ]);
  });

  it("matches unicode text literally", () => {
    expect(termOccurrenceSpans("café 🙂 café 🙂", "café 🙂")).toEqual([
      { start: 0, end: 7 },
      { start: 8, end: 15 },
    ]);
  });

  it("is case-sensitive and handles empty terms", () => {
    expect(termOccurrenceSpans("Foo foo Foo", "foo")).toEqual([
      { start: 4, end: 7 },
    ]);
    expect(termOccurrenceSpans("anything", "")).toEqual([]);
  });
});
