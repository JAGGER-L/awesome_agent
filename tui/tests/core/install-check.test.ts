import { describe, expect, it, vi } from "vitest";
import { verifyStagedCore } from "../../src/core/install-check.js";
import type { CoreSession } from "../../src/core/process.js";
import { PROTOCOL_VERSION } from "../../src/protocol/index.js";
import { PRODUCT_VERSION } from "../../src/version.js";

const initialization = {
  product_version: PRODUCT_VERSION,
  protocol_version: PROTOCOL_VERSION,
  status: "trust_required",
  interaction_id: "decision_1",
};
const denial = { accepted: true, status: "denied" };
function fixture() {
  const request = vi
    .fn()
    .mockResolvedValueOnce({ ok: true, value: initialization })
    .mockResolvedValueOnce({ ok: true, value: denial });
  return {
    rpc: {
      request,
      events: () => {
        throw new Error("Unexpected event subscription");
      },
      close: vi.fn(async () => undefined),
    },
    exit: Promise.resolve({ code: 0, signal: null, shutdown_requested: true }),
    terminate: vi.fn(async () => undefined),
    requestShutdown: vi.fn(async () => undefined),
    stderrTail: () => new Uint8Array(),
  } satisfies CoreSession;
}

describe("private staged Core handshake", () => {
  it("only initializes, denies the exact trust request and shuts down", async () => {
    const session = fixture();
    await verifyStagedCore(session);
    expect(session.rpc.request.mock.calls).toEqual([
      [
        "initialize",
        {
          client_name: "awesome",
          client_version: PRODUCT_VERSION,
          protocol_version: PROTOCOL_VERSION,
        },
      ],
      [
        "interaction.respond",
        { interaction_id: "decision_1", decision: "deny" },
      ],
    ]);
    expect(session.requestShutdown).toHaveBeenCalledOnce();
    expect(session.rpc.close).toHaveBeenCalledOnce();
    expect(session.terminate).not.toHaveBeenCalled();
  });
  it.each([
    { status: "ready" },
    { status: "state_reset_required" },
    { interaction_id: undefined },
    { product_version: "0.0.0" },
    { protocol_version: 0 },
  ])("fails closed on %o", async (change) => {
    const session = fixture();
    session.rpc.request.mockReset().mockResolvedValueOnce({
      ok: true,
      value: { ...initialization, ...change },
    });
    await expect(verifyStagedCore(session)).rejects.toThrow();
    expect(session.rpc.request).toHaveBeenCalledOnce();
    expect(session.terminate).toHaveBeenCalledOnce();
  });
  it.each([
    { status: "resolved" },
    { accepted: false },
    { error: { code: "unexpected" } },
  ])("requires a denial acknowledgement %o", async (change) => {
    const session = fixture();
    session.rpc.request
      .mockReset()
      .mockResolvedValueOnce({ ok: true, value: initialization })
      .mockResolvedValueOnce({ ok: true, value: { ...denial, ...change } });
    await expect(verifyStagedCore(session)).rejects.toThrow();
    expect(session.terminate).toHaveBeenCalledOnce();
  });
  it.each([
    "initialize",
    "shutdown",
    "exit",
    "failed_exit",
  ])("terminates when %s stalls or fails", async (stage) => {
    const session = fixture();
    const pending = new Promise<never>(() => undefined);
    if (stage === "initialize")
      session.rpc.request.mockReset().mockReturnValue(pending);
    if (stage === "shutdown") session.requestShutdown.mockReturnValue(pending);
    if (stage === "exit") session.exit = pending;
    if (stage === "failed_exit")
      session.exit = Promise.resolve({
        code: 1,
        signal: null,
        shutdown_requested: true,
      });
    await expect(verifyStagedCore(session, 20)).rejects.toThrow();
    expect(session.terminate).toHaveBeenCalledOnce();
  });
});
