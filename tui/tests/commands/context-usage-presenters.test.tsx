import { describe, expect, it } from "vitest";

import { presentCommandPayload } from "../../src/commands/presenters.js";

describe("context and usage presenters", () => {
  it("explains unchanged compaction without claiming a model call", () => {
    const result = presentCommandPayload("compact", {
      kind: "compact",
      old_covered_entry_sequence: 2,
      new_covered_entry_sequence: 2,
      usage: {
        input_tokens: 0,
        output_tokens: 0,
        reasoning_tokens: 0,
        cache_read_tokens: 0,
        cache_write_tokens: 0,
        model_calls: 0,
        tool_calls: 0,
        provider_retries: 0,
        compressions: 0,
        web_requests: 0,
        active_execution_seconds: 0,
      },
    });
    expect(result.kind).toBe("progress");
    if (result.kind !== "progress") return;
    expect(result.tone).toBe("info");
    expect(result.message).toMatch(/unchanged/i);
    expect(result.message).toContain("4 completed");
    expect(result.message).toContain("0 model calls");
  });
  it("uses the canonical context order and binary token units", () => {
    const result = presentCommandPayload("context", {
      kind: "context",
      categories: [
        { name: "files", estimated_tokens: 1_229 },
        { name: "memory", estimated_tokens: 640 },
        { name: "conversation", estimated_tokens: 4_608 },
        { name: "instructions", estimated_tokens: 12_288 },
      ],
      total_tokens: 18_739,
      budget_tokens: 262_144,
    });
    expect(result).toMatchObject({
      kind: "panel",
      rows: [
        { label: "Instructions", value: "12K" },
        { label: "Conversation", value: "4.5K" },
        { label: "Files", value: "1.2K" },
        { label: "Memory", value: "640" },
        { label: "Snapshot estimate", value: "18.3K" },
        { label: "Configured total", value: "256K" },
        { label: "Limits and sources", value: "/context details" },
      ],
    });
  });

  it("shows every usage metric on its own row", () => {
    const result = presentCommandPayload("usage", {
      kind: "usage",
      usage: {
        input_tokens: 1024,
        output_tokens: 12,
        reasoning_tokens: 4,
        cache_read_tokens: 0,
        cache_write_tokens: 0,
        model_calls: 2,
        tool_calls: 3,
        provider_retries: 1,
        compressions: 1,
        web_requests: 3,
        active_execution_seconds: 2.2,
      },
    });
    expect(result.kind).toBe("panel");
    if (result.kind !== "panel") return;
    expect("valueAlignment" in result).toBe(false);
    expect(result.rows.map((row) => row.label)).toEqual([
      "Token source",
      "Input tokens",
      "Output tokens",
      "Reasoning tokens",
      "Cache read tokens",
      "Cache write tokens",
      "Model calls",
      "Tool calls",
      "Provider retries",
      "Compressions",
      "Web reservations",
      "Active execution",
    ]);
    expect(result.rows.map((row) => row.value)).toEqual([
      "Provider totals · missing fields may show 0",
      "1K",
      "12",
      "4",
      "0",
      "0",
      "2",
      "3",
      "1",
      "1",
      "3",
      "2.2s",
    ]);
  });

  it("separates current limits, retained snapshot and hidden history", () => {
    const result = presentCommandPayload("context", {
      kind: "context_details",
      current_input_limit: 203162,
      snapshot_turn_id: "turn_saved",
      snapshot_input_limit: 1432,
      snapshot_estimated_tokens: 321,
      omitted_history_entries: 6,
      truncated_sources: 1,
      file_count: 1,
      files: [
        { path: "sample\nfile.txt", estimated_tokens: 88, truncated: true },
      ],
    });
    if (result.kind !== "panel") throw new Error("expected panel");
    expect(result.rows).toEqual(
      expect.arrayContaining([
        { label: "Current input limit", value: "203162" },
        { label: "Snapshot input limit", value: "1432" },
        { label: "History entries omitted", value: "6" },
        {
          label: "Path 1",
          value: "sample\\u000afile.txt · ~88 tokens · truncated",
        },
      ]),
    );
  });

  it("marks absent provider counts as unknown when a call was attempted", () => {
    const result = presentCommandPayload("usage", {
      kind: "usage",
      usage: {
        input_tokens: 0,
        output_tokens: 0,
        reasoning_tokens: 0,
        cache_read_tokens: 0,
        cache_write_tokens: 0,
        model_calls: 1,
        tool_calls: 0,
        provider_retries: 0,
        compressions: 0,
        web_requests: 0,
        active_execution_seconds: 1,
      },
    });
    if (result.kind !== "panel") throw new Error("expected panel");
    expect(result.rows).toContainEqual({
      label: "Input tokens",
      value: "Unknown",
    });
    expect(result.rows).toContainEqual({ label: "Model calls", value: "1" });
  });

  it("presents Web availability, authority, and disclosure together", () => {
    const result = presentCommandPayload("web", {
      kind: "web_status",
      enabled: true,
      provider: "tavily",
      available: false,
      credential_configured: false,
      proxy_configured: true,
      thread_authorized: false,
      requests_per_turn: 8,
      diagnostic_code: "tavily_credential_missing",
      disclosure: "Queries and URLs are sent to Tavily.",
    });

    expect(result).toMatchObject({ kind: "panel", title: "/web" });
    if (result.kind !== "panel") return;
    expect(result.rows).toEqual(
      expect.arrayContaining([
        { label: "Available", value: "No", status: "warning" },
        { label: "Thread access", value: "Approval required" },
        {
          label: "Diagnostic",
          value: "tavily_credential_missing",
          status: "warning",
        },
        { label: "Disclosure", value: "Queries and URLs are sent to Tavily." },
      ]),
    );
  });
});
