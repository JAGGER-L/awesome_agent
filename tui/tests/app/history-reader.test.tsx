import { render } from "ink-testing-library";
import { describe, expect, it, vi } from "vitest";

import { App } from "../../src/app/App.js";
import { CommandController } from "../../src/commands/controller.js";
import { methodSchemas, type MethodValue } from "../../src/protocol/methods.js";
import { createSurfaceStore } from "../../src/state/store.js";
import { hydrateThreadPage } from "../../src/transcript/hydrate.js";
import { loadFixtureCorpus } from "../contracts/fixture-loader.js";

type Page = MethodValue["thread.read"];
async function sample() {
  const corpus = await loadFixtureCorpus();
  const methods = corpus.files["methods.valid.json"] as {
    cases: { name: string; result: unknown }[];
  };
  const result = methodSchemas["thread.read"].result.parse(
    methods.cases.find((item) => item.name === "thread.read")?.result,
  );
  if (!result.ok) throw new Error("thread fixture");
  const source = result.value;
  const [user, answer] = source.view.entries;
  const [turn] = source.view.turns;
  if (!user || !answer || !turn) throw new Error("Missing entries");
  const head: Page = {
    ...source,
    has_more: true,
    next_before_sequence: 3,
    view: {
      ...source.view,
      entries: [{ ...user, id: "entry_head", content: "CURRENT", sequence: 3 }],
      turns: [],
      tool_activities: [],
    },
    change_sets: [],
  };
  const tail: Page = {
    ...source,
    has_more: true,
    next_before_sequence: 2,
    view: { ...source.view, entries: [answer] },
  };
  const first: Page = {
    ...source,
    has_more: false,
    view: { ...source.view, entries: [user] },
  };
  return { first, tail, head };
}

const pageUp = "\u001b[5~";
const pageDown = "\u001b[6~";

describe("manual history reader", () => {
  it("pages both ways using exclusive cursors and keeps the draft and live transcript", async () => {
    const { head, tail, first } = await sample();
    const request = vi
      .fn()
      .mockResolvedValueOnce({ ok: true, value: tail })
      .mockResolvedValueOnce({ ok: true, value: first })
      .mockResolvedValueOnce({ ok: true, value: tail });
    const store = createSurfaceStore();
    store.dispatch({ type: "hydrate.thread", thread: head });
    const saved = store.getState().committed_transcript;
    const view = render(
      <App
        store={store}
        controller={new CommandController({ request })}
        reportFatal={(error) => {
          throw error;
        }}
        width={80}
      />,
    );
    view.stdin.write("keep draft");
    await vi.waitFor(() => expect(view.lastFrame()).toContain("keep draft"));
    view.stdin.write(pageUp);
    await vi.waitFor(() =>
      expect(view.lastFrame()).toContain("The source confirms"),
    );
    expect(request).toHaveBeenCalledWith("thread.read", {
      thread_id: head.view.thread.id,
      before_sequence: 3,
      limit: 8,
    });
    view.stdin.write(pageUp);
    await vi.waitFor(() =>
      expect(view.lastFrame()).toContain("Inspect the repository"),
    );
    expect(view.lastFrame()).not.toContain("The source confirms");
    view.stdin.write(pageDown);
    await vi.waitFor(() =>
      expect(view.lastFrame()).toContain("The source confirms"),
    );
    expect(request.mock.calls.map((call) => call[1].before_sequence)).toEqual([
      3, 2, 3,
    ]);
    view.stdin.write("\u001b");
    await vi.waitFor(() => expect(view.lastFrame()).toContain("keep draft"));
    expect(view.lastFrame()).toContain("CURRENT");
    expect(store.getState().committed_transcript).toBe(saved);
    expect(store.getState().thread).toBe(head);
    view.unmount();
  });
  it("retries a failed read at the same anchor and returns from the newest page", async () => {
    const { head, tail } = await sample();
    const request = vi
      .fn()
      .mockResolvedValueOnce({ ok: false, error: { message: "Unavailable" } })
      .mockResolvedValueOnce({ ok: true, value: tail });
    const store = createSurfaceStore();
    store.dispatch({ type: "hydrate.thread", thread: head });
    const view = render(
      <App
        store={store}
        controller={new CommandController({ request })}
        reportFatal={(error) => {
          throw error;
        }}
        width={80}
      />,
    );
    view.stdin.write(pageUp);
    await vi.waitFor(() => expect(view.lastFrame()).toContain("Unavailable"));
    view.stdin.write("\r");
    await vi.waitFor(() =>
      expect(view.lastFrame()).toContain("The source confirms"),
    );
    expect(request.mock.calls[0]).toEqual(request.mock.calls[1]);
    view.stdin.write("\u0006");
    await vi.waitFor(() => expect(view.lastFrame()).toContain("CURRENT"));
    expect(request).toHaveBeenCalledTimes(2);
    view.unmount();
  });
  it("ignores a delayed reply after a thread generation switch", async () => {
    const { head, tail } = await sample();
    let resolve: (value: unknown) => void = () => undefined;
    const request = vi.fn().mockImplementation(
      () =>
        new Promise((done) => {
          resolve = done;
        }),
    );
    const store = createSurfaceStore();
    store.dispatch({ type: "hydrate.thread", thread: head });
    const view = render(
      <App
        store={store}
        controller={new CommandController({ request })}
        reportFatal={(error) => {
          throw error;
        }}
        width={70}
      />,
    );
    view.stdin.write("\u0002");
    await vi.waitFor(() => expect(request).toHaveBeenCalledTimes(1));
    view.stdin.write(pageUp);
    const next = structuredClone(head);
    next.view.thread.id = "thread_another";
    for (const entry of next.view.entries) {
      entry.thread_id = "thread_another";
      entry.content = "NEW THREAD";
    }
    store.dispatch({
      type: "thread.replaced",
      thread: next,
      application: {} as MethodValue["application.getState"],
      transcript: hydrateThreadPage(next).blocks,
    });
    await vi.waitFor(() => expect(view.lastFrame()).toContain("NEW THREAD"));
    resolve({ ok: true, value: tail });
    await new Promise((r) => setTimeout(r, 20));
    expect(request).toHaveBeenCalledTimes(1);
    expect(view.lastFrame()).not.toContain("The source confirms");
    expect(view.lastFrame()).toContain("NEW THREAD");
    view.unmount();
  });
});
