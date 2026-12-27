import { displayWidth, expandTabs } from "../layout/width.js";
import { graphemes } from "./graphemes.js";
import type { ComposerViewport } from "./model.js";

export const MAX_COMPOSER_ROWS = 8;

export function computeViewport(
  value: string,
  cursorGrapheme: number,
  requestedWidth: number,
): ComposerViewport {
  const width = Math.max(1, Math.floor(requestedWidth));
  const parts = graphemes(value);
  const cursor = Math.max(0, Math.min(parts.length, cursorGrapheme));
  const rows: string[] = [""];
  let column = 0;
  let cursorRow = 0;
  let cursorColumn = 0;

  for (let index = 0; index <= parts.length; index += 1) {
    if (index === cursor) {
      cursorRow = rows.length - 1;
      cursorColumn = column;
    }
    if (index === parts.length) break;

    const part = parts[index] ?? "";
    if (part === "\n") {
      rows.push("");
      column = 0;
      continue;
    }

    const partWidth = displayWidth(part);
    if (column > 0 && column + partWidth > width) {
      rows.push("");
      column = 0;
      if (index === cursor) {
        cursorRow = rows.length - 1;
        cursorColumn = 0;
      }
    }
    rows[rows.length - 1] += part === "\t" ? expandTabs(part) : part;
    column += partWidth;
  }

  const maxStart = Math.max(0, rows.length - MAX_COMPOSER_ROWS);
  const startRow = Math.max(
    0,
    Math.min(maxStart, cursorRow - MAX_COMPOSER_ROWS + 1),
  );
  return {
    width,
    startRow,
    rows: rows.slice(startRow, startRow + MAX_COMPOSER_ROWS),
    cursorRow: cursorRow - startRow,
    cursorColumn,
    hiddenAbove: startRow > 0,
    hiddenBelow: startRow + MAX_COMPOSER_ROWS < rows.length,
  };
}
