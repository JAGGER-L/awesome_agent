import { graphemes } from "../composer/graphemes.js";
import { displayWidth } from "../composer/viewport.js";

// Accept only literal, already escaped lines. Preserve empty lines and spaces.
export function wrapLiteral(field: string, width: number): string[] {
  const columns = Math.max(2, width);
  const rows: string[] = [];
  if (!field) return [""];
  if (/^[ -~]+$/.test(field)) {
    for (let i = 0; i < field.length; i += columns)
      rows.push(field.slice(i, i + columns));
    return rows;
  }
  let line = "";
  let used = 0;
  for (const part of graphemes(field)) {
    const size = displayWidth(part);
    if (used + size > columns && line) {
      rows.push(line);
      line = "";
      used = 0;
    }
    line += part;
    used += size;
  }
  rows.push(line);
  return rows;
}
