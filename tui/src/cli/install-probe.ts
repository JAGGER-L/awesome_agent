// Private installer entry. The installer supplies an empty working directory
// and a fresh home in a clean environment, never the invoking shell's PATH.
import { verifyStagedCore } from "../core/install-check.js";
import { startCore } from "../core/process.js";
import {
  assertSupportedNode,
  resolveCoreExecutable,
} from "./runtime-checks.js";

try {
  assertSupportedNode(process.versions.node);
  const executable = resolveCoreExecutable(process.env);
  if (
    !process.env.AWESOME_HOME ||
    process.argv.length !== 3 ||
    executable === "awesome-core" ||
    executable !== process.argv[2]
  ) {
    throw new Error("Staged Core wrapper was not selected");
  }
  const session = await startCore({ executable, cwd: process.cwd(), env: {} });
  await verifyStagedCore(session);
  process.stdout.write("core-ready\n");
} catch {
  // Only the fixed diagnostic may cross the installer boundary.
  process.stderr.write("Staged Core handshake failed.\n");
  process.exitCode = 1;
}
