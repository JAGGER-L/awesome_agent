import { render } from "ink-testing-library";
import { describe, it, expect, vi } from "vitest";
import { App } from "../../src/app/App.js";
import { InteractionController } from "../../src/lifecycle/interactions.js";
import { createSurfaceStore } from "../../src/state/store.js";
import type { PendingInteraction } from "../../src/interaction/model.js";

function start(
  kind: PendingInteraction["interaction_kind"],
  decisions: string[],
) {
  const store = createSurfaceStore({
    connection: "ready",
    thread_generation: 0,
    event_sequence: 1,
    warnings: [],
    pending_interaction: {
      interaction_id: "recovery_1",
      interaction_kind: kind,
      operation: "test",
      target: "workspace",
      prompt: "Select next action",
      choices: decisions.map((decision) => ({ decision, label: decision })),
    },
  });
  const request = vi.fn(async () => ({
    ok: true as const,
    value: { accepted: true, status: "resolved" as const },
  }));
  const exit = vi.fn(async () => undefined);
  const reportFatal = vi.fn();
  const controller = new InteractionController({
    getState: store.getState,
    subscribe: store.subscribe,
    request,
  });
  const view = render(
    <App
      store={store}
      interactionResponder={controller}
      lifecycle={{
        cancelActiveOperation: async () => undefined,
        requestExit: exit,
      }}
      reportFatal={reportFatal}
      width={82}
    />,
  );
  return { view, request, exit, reportFatal };
}

const esc = "\u001b";
const down = "\u001b[B";

describe("Interaction escape behavior", () => {
  it.each([
    "retry",
    "abort",
  ])("keeps the %s-first recovery locally, without deciding on exit", async (first) => {
    const { view, exit, request, reportFatal } = start("recovery_decision", [
      first,
      first === "retry" ? "abort" : "retry",
    ]);
    await vi.waitFor(() =>
      expect(view.lastFrame()).toContain("Esc exit options"),
    );
    view.stdin.write(esc);
    await vi.waitFor(() =>
      expect(view.lastFrame()).toContain("Exit and decide next time"),
    );
    view.stdin.write("\r");
    await vi.waitFor(() =>
      expect(view.lastFrame()).toContain("Select next action"),
    );
    expect(exit).not.toHaveBeenCalled();
    view.stdin.write(esc);
    await vi.waitFor(() =>
      expect(view.lastFrame()).toContain("Exit and decide next time"),
    );
    view.stdin.write(down);
    view.stdin.write("\r");
    view.stdin.write("\r");
    await vi.waitFor(() => expect(exit).toHaveBeenCalledTimes(1));
    expect(request).not.toHaveBeenCalled();
    expect(reportFatal).not.toHaveBeenCalled();
  });

  it("returns from the exit prompt to the previous selection and sends one explicit choice", async () => {
    const { view, request, exit } = start("recovery_decision", [
      "retry",
      "abort",
    ]);
    await vi.waitFor(() =>
      expect(view.lastFrame()).toContain("Select next action"),
    );
    view.stdin.write(down);
    view.stdin.write(esc);
    await vi.waitFor(() =>
      expect(view.lastFrame()).toContain("Exit and decide next time"),
    );
    view.stdin.write(esc);
    await vi.waitFor(() =>
      expect(view.lastFrame()).toContain("Select next action"),
    );
    expect(request).not.toHaveBeenCalled();
    view.stdin.write("\r");
    view.stdin.write(esc);
    view.stdin.write("\r");
    await vi.waitFor(() =>
      expect(request).toHaveBeenCalledWith({
        interaction_id: "recovery_1",
        decision: "abort",
      }),
    );
    expect(request).toHaveBeenCalledTimes(1);
    expect(exit).not.toHaveBeenCalled();
  });

  it.each([
    "tool_approval",
    "full_access_confirmation",
  ] as const)("declines %s once when deny is offered", async (kind) => {
    const { view, request, exit } = start(kind, [
      kind === "tool_approval" ? "allow_once" : "enable_full_access",
      "deny",
    ]);
    await vi.waitFor(() =>
      expect(view.lastFrame()).toContain("Select next action"),
    );
    view.stdin.write(esc);
    view.stdin.write(esc);
    await vi.waitFor(() =>
      expect(request).toHaveBeenCalledWith({
        interaction_id: "recovery_1",
        decision: "deny",
      }),
    );
    expect(request).toHaveBeenCalledTimes(1);
    expect(exit).not.toHaveBeenCalled();
  });
});
