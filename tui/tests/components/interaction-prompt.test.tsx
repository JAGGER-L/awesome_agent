import { render } from "ink-testing-library";
import { describe, expect, it, vi } from "vitest";

import { App } from "../../src/app/App.js";
import { InteractionPrompt } from "../../src/components/InteractionPrompt.js";
import { approvalPages } from "../../src/interaction/approval-review.js";
import { RpcProtocolError } from "../../src/protocol/client.js";
import type { SurfaceState } from "../../src/state/model.js";
import { createSurfaceStore } from "../../src/state/store.js";

const interaction = {
  interaction_id: "interaction_1",
  interaction_kind: "tool_approval" as const,
  prompt: "Do you want to run pytest?",
  operation: "run",
  target: "pytest",
  capability: "shell.execute",
  choices: [
    { decision: "allow_once", label: "Yes" },
    { decision: "deny", label: "No" },
  ],
};

async function eventually(assertion: () => void): Promise<void> {
  for (let attempt = 0; attempt < 50; attempt += 1) {
    try {
      assertion();
      return;
    } catch {
      await new Promise<void>((resolve) => setTimeout(resolve, 0));
    }
  }
  assertion();
}

describe("InteractionPrompt", () => {
  it("renders structured labels without exposing raw decisions", () => {
    const frame =
      render(
        <InteractionPrompt interaction={interaction} selected={1} />,
      ).lastFrame() ?? "";
    expect(frame).toContain("Do you want to run pytest?");
    expect(frame).toContain("No");
    expect(frame).not.toContain("allow_once");
  });

  it("displays filtered memory fields exactly once, with controls visible", () => {
    const target = JSON.stringify({
      entry: "memory_example",
      before: "old",
      after: "new\u202eend",
    });
    const pages = approvalPages(
      { ...interaction, capability: "memory.write", prompt: "Review", target },
      24,
    );
    expect(pages.join("").replaceAll("\n", "")).toBe(
      `Review${target.replace("\u202e", "\\u202e")}`,
    );
  });
  it("includes journal evidence on recovery pages", () => {
    const pages = approvalPages(
      {
        ...interaction,
        interaction_kind: "recovery_decision",
        prompt: "Abort does not undo.",
        target: `Turn evidence: ${"x".repeat(270)} /diff change_one`,
      },
      36,
    );
    expect(pages.length).toBeGreaterThan(1);
    expect(pages.join("").replaceAll("\n", "")).toContain("/diff change_one");
  });

  it("pages escaped command text without changing the decision", async () => {
    const request = {
      ...interaction,
      prompt: 'Run in "sub dir" (12.5s)?',
      target: `echo \n\u001b[31m\u202e${"x".repeat(7984)}TAIL`,
      choices: [...interaction.choices].reverse(),
    };
    const respond = vi.fn(async () => undefined);
    const view = render(
      <App
        store={createSurfaceStore({
          connection: "ready",
          thread_generation: 0,
          event_sequence: 1,
          warnings: [],
          pending_interaction: request,
        })}
        interactionResponder={{ respond }}
        reportFatal={() => undefined}
        width={36}
      />,
    );
    await eventually(() => expect(view.lastFrame()).toContain("sub dir"));
    expect(view.lastFrame()).toContain("\\n\\u001b");
    expect(view.lastFrame()).toContain("\\u202e");
    const content = () => view.lastFrame()?.replace(/[│\s]/gu, "");
    expect(content()).not.toContain("TAIL");
    expect(approvalPages(request, 36).join("").replaceAll("\n", "")).toBe(
      `${request.prompt}${JSON.stringify(request.target).replace("\u202e", "\\u202e")}`,
    );
    view.stdin.write("\u001b[F");
    await eventually(() => expect(content()).toContain('TAIL"'));
    view.stdin.write("\u001b[D");
    await eventually(() => expect(content()).not.toContain('TAIL"'));
    view.stdin.write("\u001b[C");
    await eventually(() => expect(content()).toContain('TAIL"'));
    expect(respond).not.toHaveBeenCalled();
    view.stdin.write("\r");
    await eventually(() => expect(respond).toHaveBeenCalledWith("deny"));
    expect(respond).toHaveBeenCalledOnce();
  });

  it("routes arrows and Enter through App to one interaction response", async () => {
    const respond = vi.fn(async () => undefined);
    const seed: SurfaceState = {
      connection: "ready",
      thread_generation: 0,
      event_sequence: 1,
      warnings: [],
      pending_interaction: interaction,
    };
    const view = render(
      <App
        store={createSurfaceStore(seed)}
        interactionResponder={{ respond }}
        reportFatal={() => undefined}
        width={60}
      />,
    );
    view.stdin.write("\u001b[B");
    view.stdin.write("\r");
    await eventually(() => expect(respond).toHaveBeenCalledTimes(1));
    expect(respond).toHaveBeenCalledWith("deny");
  });

  it("enters submitting state before sending an Escape rejection", async () => {
    const respond = vi.fn(async () => await new Promise<void>(() => undefined));
    const seed: SurfaceState = {
      connection: "ready",
      thread_generation: 0,
      event_sequence: 1,
      warnings: [],
      pending_interaction: interaction,
    };
    const view = render(
      <App
        store={createSurfaceStore(seed)}
        interactionResponder={{ respond }}
        reportFatal={() => undefined}
        width={60}
      />,
    );
    view.stdin.write("\u001b");
    await eventually(() => expect(view.lastFrame()).toContain("Submitting…"));
    await eventually(() => expect(respond).toHaveBeenCalledOnce());
    expect(respond).toHaveBeenCalledWith("deny");
  });

  it("removes Composer input while interaction is active", () => {
    const seed: SurfaceState = {
      connection: "ready",
      thread_generation: 0,
      event_sequence: 1,
      warnings: [],
      pending_interaction: interaction,
    };
    const view = render(
      <App
        store={createSurfaceStore(seed)}
        reportFatal={() => undefined}
        width={60}
      />,
    );
    expect(view.lastFrame()).toContain("Do you want to run pytest?");
    expect(view.lastFrame()).not.toContain("Message");
  });

  it("shows an RPC failure, permits retry, and restores Composer after resolution", async () => {
    const store = createSurfaceStore({
      connection: "ready",
      thread_generation: 0,
      event_sequence: 1,
      warnings: [],
      pending_interaction: interaction,
    });
    let attempts = 0;
    const respond = vi.fn(async () => {
      attempts += 1;
      if (attempts === 1) {
        throw new RpcProtocolError(-32603, "Internal error", {
          diagnostic_code: "core_request_failed",
        });
      }
    });
    const view = render(
      <App
        store={store}
        interactionResponder={{ respond }}
        reportFatal={() => undefined}
        width={60}
      />,
    );

    view.stdin.write("\r");
    await eventually(() =>
      expect(view.lastFrame()).toContain(
        "Awesome could not complete this request. You can retry.",
      ),
    );
    view.stdin.write("\r");
    await eventually(() => expect(respond).toHaveBeenCalledTimes(2));

    store.dispatch({
      type: "event.received",
      generation: 0,
      event: {
        version: 1,
        event_id: "event_2",
        sequence: 2,
        session_id: "session_1",
        workspace_key: "workspace_1",
        thread_id: "thread_1",
        turn_id: undefined,
        operation_id: "operation_1",
        client_message_id: undefined,
        event_type: "interaction.resolved",
        timestamp: "2026-07-12T00:00:01Z",
        payload: {
          kind: "interaction.resolved",
          interaction_id: "interaction_1",
          decision: "allow_once",
        },
      },
    });
    await eventually(() => expect(view.lastFrame()).toContain("Message"));
    expect(view.lastFrame()).not.toContain("Do you want to run pytest?");
  });
});
