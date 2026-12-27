import type { ConnectedSurface } from "../surface/controller.js";
import { visibleControls } from "../layout/literal.js";
import type { TrustCommandIntent } from "./args.js";

export async function runTrustCommand(
  surface: ConnectedSurface,
  intent: TrustCommandIntent,
  io: { writeStdout(value: string): void; writeStderr(value: string): void },
): Promise<0 | 1> {
  const response = await surface.request(
    "workspace.trust",
    intent.action === "status"
      ? { action: "status" }
      : { action: "revoke", workspace_key: intent.workspaceKey },
  );
  if (!response.ok) {
    io.writeStderr(`${visibleControls(response.error.message)}\n`);
    return 1;
  }
  const record = response.value;
  if (
    intent.action === "revoke" &&
    (record.trusted || intent.workspaceKey !== record.workspace_key)
  ) {
    io.writeStderr(
      "Cannot confirm revocation. Run awesome trust status again.\n",
    );
    return 1;
  }
  const scope = visibleControls(JSON.stringify(record.canonical_path));
  const status = record.revoked
    ? "Trust revoked"
    : record.trusted
      ? "Trusted across sessions"
      : "Not trusted";
  const lines = [`${status} · ${scope}`, record.workspace_key];
  if (record.trusted)
    lines.push(
      "Close active sessions before revoking trust.",
      `awesome trust revoke ${record.workspace_key}`,
    );
  if (record.revoked)
    lines.push(
      "History, credentials and extension settings are unchanged. Next startup will ask again.",
    );
  io.writeStdout(`${lines.join("\n")}\n`);
  return 0;
}
