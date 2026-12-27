import { PROTOCOL_VERSION, RpcClosedError } from "../protocol/index.js";
import { PRODUCT_VERSION } from "../version.js";
import type { CoreSession } from "./process.js";

async function handshake(session: CoreSession): Promise<void> {
  const reply = await session.rpc.request("initialize", {
    protocol_version: PROTOCOL_VERSION,
    client_name: "awesome",
    client_version: PRODUCT_VERSION,
  });
  if (
    !reply.ok ||
    reply.value.protocol_version !== PROTOCOL_VERSION ||
    reply.value.product_version !== PRODUCT_VERSION ||
    reply.value.status !== "trust_required" ||
    !reply.value.interaction_id
  ) {
    throw new Error("Unexpected Core initialization");
  }

  const denial = await session.rpc.request("interaction.respond", {
    interaction_id: reply.value.interaction_id,
    decision: "deny",
  });
  if (
    !denial.ok ||
    !denial.value.accepted ||
    denial.value.status !== "denied" ||
    denial.value.error
  ) {
    throw new Error("Core did not acknowledge the trust denial");
  }
  await session.requestShutdown();
  await session.rpc.close(new RpcClosedError("Installation check complete"));
  const exit = await session.exit;
  if (!exit.shutdown_requested || exit.code !== 0 || exit.signal !== null) {
    throw new Error("Core did not shut down cleanly");
  }
}

export async function verifyStagedCore(
  session: CoreSession,
  timeoutMs = 20_000,
): Promise<void> {
  let timeout: ReturnType<typeof setTimeout> | undefined;
  try {
    await Promise.race([
      handshake(session),
      new Promise<never>((_, reject) => {
        timeout = setTimeout(
          () => reject(new Error("Core check timed out")),
          timeoutMs,
        );
      }),
    ]);
  } catch (error) {
    await session.terminate();
    throw error;
  } finally {
    clearTimeout(timeout);
  }
}
