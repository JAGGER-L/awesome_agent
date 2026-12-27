import { describe, expect, it } from "vitest";

import {
  splitAtColumn,
  padColumns,
  terminalDisplayWidth,
} from "../../src/layout/width.js";

describe("terminalDisplayWidth", () => {
  it.each([
    "中",
    "👨‍👩‍👧‍👦",
    "👩‍💻",
    "🇨🇳",
    "👍🏽",
  ])("keeps %s intact on either side of a cell boundary", (glyph) => {
    const prefix = "e\u0301";
    const input = `${prefix}${glyph}尾`;
    expect(splitAtColumn(input, 2)).toEqual([prefix, `${glyph}尾`]);
    expect(splitAtColumn(input, 3)).toEqual([`${prefix}${glyph}`, "尾"]);
    expect(padColumns(input, 6)).toBe(`${input} `);
  });
  it("measures ASCII, CJK, and emoji in terminal cells", () => {
    expect(terminalDisplayWidth("awesome")).toBe(7);
    expect(terminalDisplayWidth("模型")).toBe(4);
    expect(terminalDisplayWidth("A😀B")).toBe(4);
    expect(terminalDisplayWidth("🇨🇳")).toBe(2);
    expect(terminalDisplayWidth("a\tb")).toBe(6);
    expect(terminalDisplayWidth("👨‍👩‍👧‍👦e\u0301")).toBe(3);
    expect(terminalDisplayWidth("1️⃣")).toBe(2);
  });
});
