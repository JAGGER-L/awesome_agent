import { render } from "ink-testing-library";
import { describe, expect, it } from "vitest";

import { helpForCommand } from "../../src/commands/help.js";
import { presentCommandPayload } from "../../src/commands/presenters.js";
import { CommandResultView } from "../../src/components/CommandResultView.js";

describe("change command presentation", () => {
  it("discloses the default scope, explicit ID syntax and online diagnostics", () => {
    for (const name of ["diff", "undo", "redo"]) {
      const row = helpForCommand(name)?.rows[0];
      expect(row?.usage).toBe(`/${name} [change_set_id]`);
      expect(row?.description).toMatch(/latest workspace/i);
    }
    const description = helpForCommand("doctor")?.rows[0]?.description;
    expect(description).toMatch(/online/i);
    expect(description).toMatch(/configured.*DeepSeek.*Kimi/);
  });
  it("shows one folded summary and expands exact paths", () => {
    const presentation = presentCommandPayload("undo", {
      kind: "change",
      action: "undo",
      change_set_id: "change_123",
      lifecycle: "undone",
      restored_paths: ["a.py", "b.py", "c.py"],
    });
    const collapsed =
      render(
        <CommandResultView presentation={presentation} width={80} />,
      ).lastFrame() ?? "";
    expect(collapsed).toContain("✓ Undo · 3 files · Undone · Ctrl+O to expand");
    expect(collapsed).not.toContain("a.py");
    expect(collapsed).toContain("change_123");
    const expanded =
      render(
        <CommandResultView
          presentation={presentation}
          width={80}
          detailsExpanded
        />,
      ).lastFrame() ?? "";
    expect(expanded).toContain("change_123");
    expect(expanded).toContain("a.py");
    expect(expanded).toContain("b.py");
    expect(expanded).toContain("c.py");
  });

  it("renders zero paths without a phantom detail row", () => {
    const presentation = presentCommandPayload("redo", {
      kind: "change",
      action: "redo",
      change_set_id: "change_empty",
      lifecycle: "applied",
      restored_paths: [],
    });
    const frame =
      render(
        <CommandResultView presentation={presentation} width={80} />,
      ).lastFrame() ?? "";
    expect(frame).toContain("✓ Redo · 0 files · Applied");
    expect(frame).not.toContain("File 1");
    expect(frame).toContain("change_empty");
  });
});
