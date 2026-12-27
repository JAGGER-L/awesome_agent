import { describe, expect, it } from "vitest";

import type { MethodValue } from "../../src/protocol/index.js";
import { historyRows, isEarlierPage } from "../../src/transcript/history.js";
import { hydrateThreadPage } from "../../src/transcript/hydrate.js";

function page(): MethodValue["thread.read"] {
  const now = "2026-07-11T08:00:00Z";
  return {
    has_more: true,
    view: {
      thread: {
        id: "thread_1",
        workspace_key: "ws_1",
        title: "Thread",
        title_source: "automatic",
        thinking_enabled: false,
        skill_mode: "auto",
        lineage: null,
        created_at: now,
        updated_at: now,
      },
      entries: [
        {
          id: "entry_user",
          thread_id: "thread_1",
          sequence: 1,
          kind: "user_message",
          content: "Inspect",
          client_message_id: "client_1",
          metadata: {},
          created_at: now,
        },
        {
          id: "entry_assistant",
          thread_id: "thread_1",
          sequence: 2,
          kind: "assistant_message",
          content: "Done",
          metadata: {
            citations: [
              {
                id: "S1",
                title: "Primary source",
                url: "https://example.com/source",
              },
            ],
          },
          created_at: now,
        },
        {
          id: "entry_direct",
          thread_id: "thread_1",
          sequence: 3,
          kind: "direct_command",
          content: "git status",
          metadata: { operation_id: "operation_direct" },
          created_at: now,
        },
      ],
      turns: [
        {
          id: "turn_1",
          assistant_entry_id: "entry_assistant",
          status: "completed",
        } as never,
      ],
      tool_activities: [
        {
          call_id: "call_1",
          turn_id: "turn_1",
          operation_id: "operation_1",
          sequence: 1,
          tool_name: "read_file",
          outcome: "success",
          result_summary: "Read file",
          duration_ms: 12,
        } as never,
        {
          call_id: "call_2",
          operation_id: "operation_direct",
          sequence: 2,
          tool_name: "execute",
          outcome: "error",
          result_summary: "Command failed",
          error_code: "exit_1",
          duration_ms: 20,
        } as never,
      ],
    },
    change_sets: [
      {
        change_set_id: "change_1",
        turn_id: "turn_1",
        lifecycle: "sealed",
        changes: [
          {
            kind: "text_file",
            path: "src/a.py",
            change_kind: "updated",
            additions: 2,
            deletions: 1,
          },
        ],
        created_at: now,
      } as never,
    ],
  };
}

describe("hydrateThreadPage", () => {
  it("renders each split turn's activity only once, escaping terminal controls and wrapping CJK", () => {
    const p = page();
    const [user, answer] = p.view.entries;
    if (!user || !answer) throw new Error("test requires a complete turn");
    p.view.entries = [answer];
    const response = historyRows(p, 72);
    p.view.entries = [{ ...user, content: "一二三四\n\u001b[2J" }];
    const prompt = historyRows(p, 6);
    const all = [...prompt, ...response].join("\n");
    expect(all.match(/read_file/g)).toHaveLength(1);
    expect(all.match(/change_1/g)).toHaveLength(1);
    expect(prompt).toEqual(["You · ", "一二三", "四", "\\u001b", "[2J"]);
  });
  it("rejects cross-thread, overlapping and non-progressing pages", () => {
    const p = page();
    p.next_before_sequence = 1;
    expect(isEarlierPage(p, "thread_1", "ws_1", 4)).toBe(true);
    expect(isEarlierPage(p, "thread_1", "ws_2", 4)).toBe(false);
    expect(isEarlierPage(p, "thread_2", "ws_1", 4)).toBe(false);
    expect(isEarlierPage(p, "thread_1", "ws_1", 3)).toBe(false);
    expect(
      isEarlierPage({ ...p, next_before_sequence: 4 }, "thread_1", "ws_1", 4),
    ).toBe(false);
    p.view.entries.reverse();
    expect(isEarlierPage(p, "thread_1", "ws_1", 4)).toBe(false);
  });
  it("separates earlier entries from recorded summary coverage on every branch", () => {
    const branch = page();
    branch.view.thread.lineage = {
      kind: "fork",
      source_thread_id: "thread_parent",
      source_turn_id: "turn_source",
    };
    const collapsed = hydrateThreadPage(branch).blocks[0];
    expect(collapsed).toMatchObject({
      kind: "omitted_history",
      message: expect.stringContaining("Earlier entries"),
    });
    expect(JSON.stringify(collapsed)).not.toMatch(
      /summary|available to Agent/i,
    );
    branch.view.summary = {
      thread_id: "thread_1",
      content: "not shown",
      content_hash: "a".repeat(64),
      covered_entry_sequence: 2,
      covered_turn_count: 1,
      estimated_tokens: 10,
      provider: "deepseek",
      model: "deepseek/deepseek-v4-flash",
      updated_at: "2026-07-11T08:00:00Z",
    };
    const partial = hydrateThreadPage(branch).blocks[0];
    expect(partial).toMatchObject({
      message: expect.stringContaining("summary through #2"),
    });
    expect(JSON.stringify(partial)).not.toMatch(
      /not shown|available to Agent/i,
    );
  });
  it("projects one bounded durable page in deterministic order", () => {
    const projection = hydrateThreadPage(page());
    expect(projection.blocks.map((block) => block.kind)).toEqual([
      "omitted_history",
      "user",
      "tools",
      "change",
      "assistant",
      "direct_command",
      "tools",
    ]);
    expect(projection.blocks[0]).toMatchObject({ key: "history:omitted" });
    expect(projection.blocks[1]).toMatchObject({
      key: "user:client_1",
      client_message_id: "client_1",
      status: "persisted",
    });
    expect(projection.blocks[2]).toMatchObject({
      kind: "tools",
      items: [{ name: "read_file", summary: "Read file" }],
    });
    expect(projection.blocks[3]).toMatchObject({
      kind: "change",
      changes: [expect.objectContaining({ path: "src/a.py" })],
    });
    expect(projection.blocks[4]).toMatchObject({
      kind: "assistant",
      citations: [expect.objectContaining({ id: "S1" })],
    });
    expect(projection.blocks[6]).toMatchObject({
      kind: "tools",
      items: [{ outcome: "error", error_code: "exit_1" }],
    });
  });

  it("does not add an omission block when the page is complete", () => {
    const complete = { ...page(), has_more: false };
    expect(
      hydrateThreadPage(complete).blocks.some(
        (block) => block.kind === "omitted_history",
      ),
    ).toBe(false);
  });

  it("hydrates durable summaries without ephemeral thinking or details", () => {
    const projection = hydrateThreadPage(page());
    expect(
      projection.blocks.some(
        (block) => block.kind === "thinking" || block.kind === "worked",
      ),
    ).toBe(false);
    const tools = projection.blocks.filter((block) => block.kind === "tools");
    expect(tools.flatMap((block) => block.items)).toEqual(
      expect.not.arrayContaining([
        expect.objectContaining({ detail: expect.anything() }),
      ]),
    );
  });
});
