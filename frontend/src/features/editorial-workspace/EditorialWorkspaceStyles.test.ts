import { describe, expect, it } from "vitest";

import css from "./editorialWorkspace.css?raw";

function readCssRule(selector: string): string {
  const matchingRule = [...css.matchAll(/([^{}]+)\{([^{}]*)\}/g)].find(
    ([, selectors]) =>
      selectors?.split(",").some((candidate) => candidate.trim() === selector),
  );
  const declarations = matchingRule?.[2];
  if (!declarations) throw new Error(`Missing CSS rule: ${selector}`);
  return declarations.replace(/\s+/g, " ");
}

const contrastTokenMap = {
  foregrounds: [
    "ink",
    "muted",
    "link",
    "brand",
    "warning",
    "danger",
    "technical",
    "malware",
  ],
  surfaces: [
    "page",
    "panel",
    "white",
    "disabled-surface",
    "outline-hover",
    "outline-selected",
    "block-selected",
    "document-hover",
  ],
  controlBoundaries: [
    "control-border",
    "divider",
    "divider-strong",
    "focus-ring",
    "attention-indicator",
  ],
} as const;

function readToken(name: string): string {
  const rootTokens = css.match(/:root\s*\{([^}]*)\}/s)?.[1];
  const declaration = rootTokens?.match(
    new RegExp(`--editorial-${name}\\s*:\\s*([^;]+);`),
  )?.[1];
  if (!declaration) {
    throw new Error(`Missing editorial contrast token: ${name}`);
  }
  const hex = declaration.match(/#[0-9a-fA-F]{6}/)?.[0];
  if (hex) return hex;

  const rgba = declaration.match(
    /rgb\(\s*(\d+)\s+(\d+)\s+(\d+)\s*\/\s*(\d+)%\s*\)/,
  );
  if (!rgba) throw new Error(`Invalid editorial contrast token: ${name}`);
  const alphaPercent = Number(rgba[4]);
  const page = readToken("page");
  const rgbChannels = [Number(rgba[1]), Number(rgba[2]), Number(rgba[3])];
  const compositedChannels = rgbChannels.map((foreground, index) => {
    const offset = [1, 3, 5][index];
    if (offset === undefined) throw new Error("Invalid RGB color token.");
    const background = Number.parseInt(page.slice(offset, offset + 2), 16);
    return Math.round(
      foreground * (alphaPercent / 100) + background * (1 - alphaPercent / 100),
    );
  });
  return `#${compositedChannels
    .map((channel) => channel.toString(16).padStart(2, "0"))
    .join("")}`;
}

function relativeLuminance(hex: string): number {
  const channels = [1, 3, 5].map(
    (offset) => Number.parseInt(hex.slice(offset, offset + 2), 16) / 255,
  );
  const linear = channels.map((channel) =>
    channel <= 0.04045 ? channel / 12.92 : ((channel + 0.055) / 1.055) ** 2.4,
  );
  const [red, green, blue] = linear;
  if (red === undefined || green === undefined || blue === undefined) {
    throw new Error(`Invalid editorial contrast token: ${hex}`);
  }
  return red * 0.2126 + green * 0.7152 + blue * 0.0722;
}

function contrastRatio(first: string, second: string): number {
  const luminances = [relativeLuminance(first), relativeLuminance(second)].sort(
    (a, b) => b - a,
  );
  const [lighter, darker] = luminances;
  if (lighter === undefined || darker === undefined) {
    throw new Error("Could not calculate editorial contrast ratio.");
  }
  return (lighter + 0.05) / (darker + 0.05);
}

describe("editorial workspace visual accessibility", () => {
  it("keeps every declared text and surface pair at WCAG AA", () => {
    for (const foreground of contrastTokenMap.foregrounds) {
      for (const surface of contrastTokenMap.surfaces) {
        expect(
          contrastRatio(readToken(foreground), readToken(surface)),
          `${foreground} on ${surface}`,
        ).toBeGreaterThanOrEqual(4.5);
      }
    }

    expect(
      contrastRatio(readToken("white"), readToken("brand")),
    ).toBeGreaterThanOrEqual(4.5);
  });

  it("routes every stylesheet color declaration through its token map", () => {
    const rules = css.replace(/:root\s*\{[^}]*\}/s, "");
    const declarations = rules.matchAll(
      /(?:^|\s)(color|background(?:-color)?|border(?:(?:-(?:top|right|bottom|left))?(?:-color)?)?|outline)\s*:\s*([^;]+);/gm,
    );

    for (const [, property, value] of declarations) {
      expect(
        value,
        `${property} declaration must use a token or be transparent`,
      ).toMatch(/var\(--editorial-[\w-]+\)|transparent|^\s*0\s*$/);
    }
  });

  it("keeps control borders and focus rings at 3:1 on every surface", () => {
    for (const boundary of contrastTokenMap.controlBoundaries) {
      for (const surface of contrastTokenMap.surfaces) {
        expect(
          contrastRatio(readToken(boundary), readToken(surface)),
          `${boundary} on ${surface}`,
        ).toBeGreaterThanOrEqual(3);
      }
    }

    for (const scrimSurface of ["scrim-tablet", "scrim-drawer"]) {
      expect(
        contrastRatio(readToken("focus-ring"), readToken(scrimSurface)),
        `focus-ring on ${scrimSurface}`,
      ).toBeGreaterThanOrEqual(3);
    }
  });

  it("gives the technical details disclosure a 44px touch target", () => {
    const summaryRule = css.match(
      /\.editorial-technical-details\s+summary\s*\{([^}]*)\}/,
    )?.[1];
    const minimumHeight = summaryRule?.match(/min-height:\s*(\d+)px/)?.[1];

    expect(Number(minimumHeight)).toBeGreaterThanOrEqual(44);
  });

  it("keeps the enlarged image fitted or scrollable at natural size", () => {
    const imageRule = css.match(
      /\.editorial-image-viewer__image\s*\{([^}]*)\}/,
    )?.[1];
    const naturalSizeRule = css.match(
      /\.editorial-image-viewer__image--natural\s*\{([^}]*)\}/,
    )?.[1];
    const viewportRule = css.match(
      /\.editorial-image-viewer__viewport\s*\{([^}]*)\}/,
    )?.[1];

    expect(imageRule).toContain("max-width: 90vw");
    expect(imageRule).toContain("max-height: calc(90vh - 9rem)");
    expect(imageRule).toContain("object-fit: contain");
    expect(naturalSizeRule).toContain("max-width: none");
    expect(naturalSizeRule).toContain("max-height: none");
    expect(viewportRule).toContain("overflow: auto");
  });

  it("keeps the desktop inspector wide while preserving the outline and document", () => {
    const gridRule = readCssRule(".editorial-workspace__grid");

    expect(gridRule).toMatch(
      /grid-template-columns:\s*minmax\(220px, 250px\)\s+minmax\(0, 1fr\)\s+minmax\(\s*24rem, 30rem\s*\)/,
    );
  });

  it("contains proposal content and scrolls wide tables without breaking normal words", () => {
    const cardRule = readCssRule(".editorial-proposal-card");
    const tableBoxesRule = readCssRule(
      ".editorial-proposal-card__table-anchor",
    );
    const tableScrollRule = readCssRule(
      ".editorial-visual-insertion__table-scroll",
    );
    const tableRule = readCssRule(
      ".editorial-visual-insertion__table-scroll table",
    );
    const tableCellRule = readCssRule(
      ".editorial-proposal-card .editorial-visual-insertion__table-scroll th",
    );

    expect(cardRule).toContain("box-sizing: border-box");
    expect(cardRule).toContain("min-width: 0");
    expect(cardRule).toContain("max-width: 100%");
    expect(tableBoxesRule).toContain("box-sizing: border-box");
    expect(tableBoxesRule).toContain("min-width: 0");
    expect(tableBoxesRule).toContain("max-width: 100%");
    expect(tableScrollRule).toContain("box-sizing: border-box");
    expect(tableScrollRule).toContain("min-width: 0");
    expect(tableScrollRule).toContain("max-width: 100%");
    expect(tableScrollRule).toContain("overflow-x: auto");
    expect(tableRule).toContain("table-layout: auto");
    expect(tableCellRule).toContain("overflow-wrap: normal");
    expect(tableCellRule).toContain("word-break: normal");
  });

  it("lets a prefilled Bridge message grow within a bounded composer", () => {
    const composerRule = readCssRule(
      ".editorial-conversation__composer textarea",
    );

    expect(composerRule).toContain("field-sizing: content");
    expect(composerRule).toContain("min-height: 6rem");
    expect(composerRule).toContain("max-height: 18rem");
    expect(composerRule).toContain("resize: vertical");
  });
});
