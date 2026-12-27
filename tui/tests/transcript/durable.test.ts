import { describe, expect, it } from "vitest";

import { applyCommandEffect } from "../../src/commands/effects.js";
import { methodSchemas } from "../../src/protocol/methods.js";
import { createSurfaceStore } from "../../src/state/index.js";
import { hydrateThreadPage } from "../../src/transcript/hydrate.js";
import {
  mergeTranscriptBlocks,
  refreshTranscriptBlocks,
} from "../../src/transcript/merge.js";
import { reconcileTerminalTurn } from "../../src/transcript/reconcile.js";
import { loadFixtureCorpus } from "../contracts/fixture-loader.js";

async function fixture() {
  const corpus = await loadFixtureCorpus();
  const methods = corpus.files["methods.valid.json"] as {
    cases: Array<{ name: string; result: unknown }>;
  };
  const result = methodSchemas["thread.read"].result.parse(
    methods.cases.find((item) => item.name === "thread.read")?.result,
  );
  if (!result.ok) throw new Error("Missing thread.read fixture");
  const page = result.value;
  const [change] = page.change_sets;
  const [turn] = page.view.turns;
  if (!change?.operation_id || !turn || !change.turn_id)
    throw new Error("Missing dual identities");
  const live = {
    operation_id: change.operation_id,
    turn_id: turn.id,
    terminal: true,
    blocks: [],
  };
  return { page, change, turn, live };
}

describe("durable Thread evidence", () => {
  it("retains even empty Turn evidence without inventing an activity", async () => {
    const { page, change, live } = await fixture();
    const orphan = { ...change, operation_id: undefined, changes: [] };
    const history = {
      ...page,
      view: { ...page.view, tool_activities: [] },
      change_sets: [orphan],
    };
    for (const blocks of [
      hydrateThreadPage(history).blocks,
      reconcileTerminalTurn(live, history).blocks,
    ]) {
      expect(blocks.filter((b) => b.kind === "change")).toMatchObject([
        {
          change_set_id: change.change_set_id,
          audit_missing: true,
          changes: [],
        },
      ]);
    }
  });

  it("preserves the shared v5 change set across both projections and a split page", async () => {
    const { page, change, live } = await fixture();
    const expected = reconcileTerminalTurn(live, page).blocks.filter(
      (block) => block.kind === "change",
    );
    expect(expected).toHaveLength(1);
    expect(expected[0]?.changes).toHaveLength(4);
    expect(
      hydrateThreadPage(page).blocks.filter((block) => block.kind === "change"),
    ).toEqual(expected);
    const halves = page.view.entries.map(
      (entry) =>
        hydrateThreadPage({ ...page, view: { ...page.view, entries: [entry] } })
          .blocks,
    );
    const merged = mergeTranscriptBlocks(...halves, ...halves);
    expect(merged.filter((block) => block.kind === "change")).toEqual(expected);
    expect(merged.filter((block) => block.kind === "assistant")).toHaveLength(
      1,
    );
    expect(expected[0]?.change_set_id).toBe(change.change_set_id);
  });

  it.each([
    "failed",
    "cancelled",
  ] as const)("anchors %s evidence at the user and never attaches Agent evidence to Direct", async (status) => {
    const { page, change, turn, live } = await fixture();
    const thread_id = page.view.thread.id;
    const created_at = turn.created_at;
    const operation_id = live.operation_id;
    const activity = {
      thread_id,
      operation_id,
      sequence: 1,
      tool_name: "execute",
      outcome: "success",
      input_summary: "",
      result_summary: "Exit code 0",
      duration_ms: 2,
      created_at,
    };
    const projected = methodSchemas["thread.read"].value.parse({
      ...page,
      view: {
        ...page.view,
        turns: [
          {
            ...turn,
            status,
            assistant_entry_id: undefined,
            termination_reason: status,
            error_code: status,
          },
        ],
        entries: [
          ...page.view.entries.filter((entry) => entry.kind === "user_message"),
          {
            id: "entry_direct",
            kind: "direct_command",
            thread_id,
            sequence: 3,
            content: "direct",
            metadata: { operation_id },
            created_at,
          },
        ],
        tool_activities: [
          {
            ...activity,
            origin: "agent",
            turn_id: turn.id,
            id: "activity_agent",
            call_id: "agent_call",
          },
          {
            ...activity,
            origin: "direct",
            id: "activity_direct",
            call_id: "direct_call",
            sequence: 2,
          },
        ],
      },
      change_sets: [
        change,
        { ...change, change_set_id: "change_direct", turn_id: undefined },
      ],
    });
    const history = hydrateThreadPage(projected).blocks;
    expect(
      history
        .filter((block) => block.kind === "tools")
        .map((block) => block.items.map((item) => item.call_id)),
    ).toEqual([["agent_call"], ["direct_call"]]);
    expect(
      history
        .filter((block) => block.kind === "error")
        .map((block) => block.code),
    ).toEqual([status]);
    expect(
      history
        .filter((block) => block.kind === "change")
        .map((block) => block.change_set_id),
    ).toEqual([change.change_set_id, "change_direct"]);
    const confirmed = reconcileTerminalTurn(live, projected).blocks;
    expect(confirmed.filter((block) => block.kind === "error")).toHaveLength(1);
    expect(confirmed.filter((block) => block.kind === "change")).toHaveLength(
      1,
    );
    expect(confirmed.filter((block) => block.kind === "tools")).toHaveLength(1);
  });

  it("refreshes a live answer and its citations without duplicates after reconnect", async () => {
    const { page, change, live } = await fixture();
    const answer = page.view.entries.find(
      (entry) => entry.kind === "assistant_message",
    );
    if (!answer) throw new Error("Assistant fixture missing");
    const result = reconcileTerminalTurn(
      {
        ...live,
        blocks: [
          { key: "live:answer", kind: "assistant", text: answer.content },
        ],
      },
      page,
    );
    const durable = hydrateThreadPage({
      ...page,
      change_sets: [{ ...change, lifecycle: "undone" }],
    }).blocks;
    const refreshed = refreshTranscriptBlocks(result.blocks, durable);
    expect(
      refreshed.filter((block) => block.kind === "assistant"),
    ).toMatchObject([{ citations: answer.metadata.citations }]);
    expect(refreshed.filter((block) => block.kind === "change")).toMatchObject([
      { lifecycle: "undone" },
    ]);
  });

  it("keeps an old contradictory answer with a visible warning", async () => {
    const { page, turn } = await fixture();
    page.view.turns = [{ ...turn, termination_reason: "model_timeout" }];
    const history = hydrateThreadPage(page).blocks;
    expect(history.filter((block) => block.kind === "assistant")).toHaveLength(
      1,
    );
    expect(
      history.find((block) => block.kind === "warning")?.message,
    ).toContain("model_timeout");
  });

  it("retains hydrated facts across local entries and updates only the restored set", async () => {
    const { page, change } = await fixture();
    const store = createSurfaceStore();
    store.dispatch({ type: "hydrate.thread", thread: page });
    store.dispatch({
      type: "transcript.command.submitted",
      submission_id: "cmd",
      text: "/undo",
      generation: 0,
    });
    for (const [action, lifecycle] of [
      ["undo", "undone"],
      ["redo", "applied"],
    ] as const) {
      applyCommandEffect(
        {
          kind: "change",
          action,
          lifecycle,
          change_set_id: change.change_set_id,
          restored_paths: [],
        },
        store,
      );
      const state = store.getState();
      expect(
        state.committed_transcript?.filter((block) => block.kind === "change"),
      ).toMatchObject([{ lifecycle }]);
      expect(
        state.committed_transcript?.filter(
          (block) => block.kind === "assistant",
        ),
      ).toHaveLength(1);
      expect(state.thread?.change_sets[0]?.lifecycle).toBe(lifecycle);
    }
  });
});
