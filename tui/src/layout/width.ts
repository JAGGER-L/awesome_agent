import { graphemes } from "../composer/graphemes.js";

// Fixed display expansion avoids host-specific tab stops. Keep submitted text intact.
const tabSpaces = "    ";
export function expandTabs(value: string): string {
  return value.replaceAll("\t", tabSpaces);
}

export function displayWidth(grapheme: string): number {
  if (grapheme === "\t") return tabSpaces.length;
  if (!grapheme || /^[\p{Mark}\p{Cf}\p{Cc}]+$/u.test(grapheme)) return 0;
  if (/\p{Emoji_Presentation}|\uFE0F|\u20E3/u.test(grapheme)) return 2;
  const codePoint = grapheme.codePointAt(0) ?? 0;
  return isWideCodePoint(codePoint) ? 2 : 1;
}

function isWideCodePoint(codePoint: number): boolean {
  return (
    codePoint >= 0x1100 &&
    (codePoint <= 0x115f ||
      codePoint === 0x2329 ||
      codePoint === 0x232a ||
      (codePoint >= 0x2e80 && codePoint <= 0xa4cf && codePoint !== 0x303f) ||
      (codePoint >= 0xac00 && codePoint <= 0xd7a3) ||
      (codePoint >= 0xf900 && codePoint <= 0xfaff) ||
      (codePoint >= 0xfe10 && codePoint <= 0xfe19) ||
      (codePoint >= 0xfe30 && codePoint <= 0xfe6f) ||
      (codePoint >= 0xff00 && codePoint <= 0xff60) ||
      (codePoint >= 0xffe0 && codePoint <= 0xffe6) ||
      (codePoint >= 0x20000 && codePoint <= 0x3fffd))
  );
}

export function terminalDisplayWidth(value: string): number {
  if (/^[ -~]*$/.test(value)) return value.length;
  return graphemes(value).reduce(
    (total, grapheme) => total + displayWidth(grapheme),
    0,
  );
}

export function padColumns(value: string, width: number): string {
  return value + " ".repeat(Math.max(0, width - terminalDisplayWidth(value)));
}

// Advance once, stopping before a grapheme that crosses the boundary.
export function splitAtColumn(
  value: string,
  column: number,
): readonly [string, string] {
  let used = 0;
  let offset = 0;
  for (const part of graphemes(value)) {
    const cells = displayWidth(part);
    if (used + cells > column) break;
    used += cells;
    offset += part.length;
  }
  return [value.slice(0, offset), value.slice(offset)];
}
