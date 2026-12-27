import { mkdir, rm, writeFile } from "node:fs/promises";
import { join, resolve } from "node:path";

import { afterEach, describe, expect, it, vi } from "vitest";

import { runCli, type CliDependencies } from "../../src/cli/main.js";
import { connectSurface } from "../../src/surface/controller.js";
import { beginStartup } from "../../src/surface/startup.js";
import { createCoreWrapper } from "../fixtures/core-wrapper.js";
import { createCanonicalTemporaryRoot } from "../fixtures/temporary-root.js";

const temporary: string[] = [];

afterEach(async () => {
  await Promise.all(
    temporary
      .splice(0)
      .map((path) => rm(path, { recursive: true, force: true })),
  );
});

describe("headless CLI through the real private Core", () => {
  const cases = (["text", "json"] as const).flatMap((format) =>
    (["deepseek", "kimi"] as const).flatMap((provider) =>
      (["ok", "early", "late", "missing_finish"] as const).map((scenario) => ({
        format,
        provider,
        scenario,
      })),
    ),
  );
  it.each(
    cases,
  )("checks $provider $scenario in $format through the adapter", async ({
    format,
    provider,
    scenario,
  }) => {
    const root = await createCanonicalTemporaryRoot("awesome-headless-");
    temporary.push(root);
    const home = join(root, "home");
    const workspace = join(root, "workspace");
    const wrappers = join(root, "bin");
    await mkdir(workspace);
    await mkdir(home);
    const model =
      provider === "kimi" ? "kimi/kimi-k2.6" : "deepseek/deepseek-v4-flash";
    await writeFile(
      join(home, "config.yaml"),
      `version: 2\nproviders:\n  default_model: ${model}\n`,
      "utf8",
    );
    await writeFile(join(workspace, "sample.txt"), "fixture source", "utf8");
    const wrapper = await createCoreWrapper({
      directory: wrappers,
      repository: resolve(".."),
    });
    const executable =
      process.platform === "win32"
        ? join(wrappers, "awesome-core.cmd")
        : "awesome-core";
    const stdout: string[] = [];
    const stderr: string[] = [];
    const dependencies: CliDependencies = {
      argv: [
        "run",
        "return the fixture answer",
        "--trust-workspace",
        "--format",
        format,
      ],
      cwd: () => workspace,
      env: {
        ...wrapper.environment,
        AWESOME_HOME: home,
        AWESOME_WORKSPACE: workspace,
        AWESOME_FAKE_PROVIDER: provider,
        AWESOME_FAKE_STREAM: scenario,
        PYTHONUNBUFFERED: "1",
        UV_NO_SYNC: "1",
      },
      nodeVersion: "22.23.1",
      stdinIsTTY: false,
      stdoutIsTTY: false,
      stdoutColorDepth: undefined,
      coreExecutable: executable,
      writeStdout: (value) => stdout.push(value),
      writeStderr: (value) => stderr.push(value),
      startSurface: async (options) =>
        await connectSurface({ ...options, executable }),
      startApplication: beginStartup,
      renderApplication: vi.fn(async () => {
        throw new Error("Ink must not render for awesome run");
      }),
    };

    if (scenario === "ok" && format === "text") {
      const settings = join(home, "config.yaml");
      const base = `version: 2\nproviders:\n  default_model: ${model}\n`;
      await writeFile(
        settings,
        `${base}budgets:\n  total_context_tokens: 36409\n`,
        "utf8",
      );
      await expect(runCli(dependencies)).resolves.toBe(1);
      expect(stdout).toEqual([]);
      expect(stderr.join("")).toContain("budgets.total_context_tokens");
      expect(stderr.join("")).toContain("36411");
      stderr.length = 0;
      await writeFile(settings, base, "utf8");
    }
    if (scenario !== "ok") {
      await expect(runCli(dependencies)).resolves.toBe(1);
      expect(stdout).toEqual([]);
      expect(stderr.join("")).toContain(
        scenario === "missing_finish"
          ? "model_provider_protocol"
          : "model_timeout",
      );
      expect(stderr.join("")).not.toContain("partial");
      expect(dependencies.renderApplication).not.toHaveBeenCalled();
      return;
    }
    await expect(runCli(dependencies)).resolves.toBe(0);

    expect(stderr).toEqual([]);
    expect(dependencies.renderApplication).not.toHaveBeenCalled();
    if (format === "text") {
      expect(stdout.join("")).toBe("fixture done\n");
    } else {
      expect(stdout).toHaveLength(1);
      expect(JSON.parse(stdout[0] ?? "")).toMatchObject({
        version: 2,
        type: "awesome.run.result",
        text: "fixture done",
        citations: [],
      });
      const result = JSON.parse(stdout[0] ?? "") as {
        thread_id: string;
        turn_id: string;
      };
      const runInThread = async (threadId: string) => {
        stdout.length = stderr.length = 0;
        return await runCli({
          ...dependencies,
          argv: [...dependencies.argv, "--thread", threadId],
        });
      };
      await expect(
        runInThread(result.thread_id.slice(0, "thread_".length + 8)),
      ).resolves.toBe(1);
      expect(stdout).toEqual([]);
      expect(stderr.join("")).toContain("full Thread ID");
      await expect(runInThread(result.thread_id)).resolves.toBe(0);
      expect(stderr).toEqual([]);
      expect(JSON.parse(stdout[0] ?? "")).toMatchObject({
        thread_id: result.thread_id,
        turn_id: expect.not.stringMatching(result.turn_id),
      });
      if (provider === "deepseek") {
        const invoke = async (...argv: string[]) => {
          stdout.length = stderr.length = 0;
          return await runCli({ ...dependencies, argv });
        };
        expect(await invoke("trust", "status")).toBe(0);
        const key = stdout
          .join("")
          .match(/awesome trust revoke (ws_[a-f0-9]{32})/u)?.[1];
        if (!key) throw new Error("Missing confirmed target");
        expect(await invoke("trust", "revoke", key)).toBe(0);
        expect(stdout.join("")).toContain("Trust revoked");
        expect(
          await invoke("run", "verify", "--thread", result.thread_id),
        ).toBe(3);
        expect(stdout).toEqual([]);
        expect(stderr.join("")).toContain("Workspace trust is required");
        expect(await invoke("trust", "status")).toBe(0);
        expect(stdout.join("")).toContain("Not trusted");
        expect(await runInThread(result.thread_id)).toBe(0);
        expect(JSON.parse(stdout.join(""))).toMatchObject({
          thread_id: result.thread_id,
        });
      }
    }
  }, 60_000);
});
