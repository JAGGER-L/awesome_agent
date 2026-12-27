import { render, type Instance } from "ink";
import {
  useCallback,
  useEffect,
  useMemo,
  useState,
  useSyncExternalStore,
} from "react";

import {
  createClipboardAdapter,
  type ClipboardAdapter,
} from "../adapters/clipboard.js";
import { App } from "../app/App.js";
import { CommandController } from "../commands/controller.js";
import { LocalCommandService } from "../commands/local.js";
import { AppErrorBoundary } from "../components/AppErrorBoundary.js";
import { FatalScreen } from "../components/FatalScreen.js";
import { Picker } from "../components/Picker.js";
import {
  StateResetPrompt,
  stateResetDecision,
} from "../components/StateResetPrompt.js";
import { ThemeProvider } from "../components/theme.js";
import { TrustPrompt } from "../components/TrustPrompt.js";
import { UI_PREFERENCES_CURRENT } from "../contract-versions.js";
import { CoreSpawnError } from "../core/errors.js";
import type { CoreLaunchOptions } from "../core/process.js";
import { CancellationController } from "../lifecycle/cancellation.js";
import { ExitController, type ExitReason } from "../lifecycle/exit.js";
import {
  toFatalState,
  type FatalState,
  RenderFailure,
} from "../lifecycle/fatal.js";
import {
  ReconnectController,
  type ReconnectContext,
} from "../lifecycle/reconnect.js";
import { InteractionController } from "../lifecycle/interactions.js";
import {
  routeTerminalKey,
  type TerminalKey,
} from "../interaction/key-router.js";
import type { TerminalUiState, UiMode } from "../interaction/model.js";
import { initialTerminalUiState } from "../interaction/reducer.js";
import { TerminalInput } from "../interaction/TerminalInput.js";
import { useTerminalUi } from "../interaction/use-terminal-ui.js";
import { resolveAwesomeHome } from "../preferences/paths.js";
import { loadPreferences, savePreferences } from "../preferences/store.js";
import {
  detectColorCapability,
  resolveTheme,
  type ThemePreference,
} from "../preferences/theme.js";
import type { SurfaceStore } from "../state/index.js";
import {
  connectSurface,
  type ConnectedSurface,
} from "../surface/controller.js";
import { beginStartup, type StartupResult } from "../surface/startup.js";
import { PRODUCT_VERSION } from "../version.js";
import {
  CLI_HELP,
  LaunchArgumentError,
  parseCliIntent,
  type HeadlessRunIntent,
  type LaunchIntent,
  type SkillCommandIntent,
  type TrustCommandIntent,
} from "./args.js";
import {
  runHeadless,
  type HeadlessExitCode,
  type HeadlessIo,
} from "./headless.js";
import {
  assertInteractiveTerminal,
  assertSupportedNode,
  resolveCoreExecutable,
  RuntimeCheckError,
} from "./runtime-checks.js";
import {
  confirmSkillRemoval,
  runSkillCommand,
  type SkillCommandExitCode,
  type SkillCommandIo,
} from "./skills.js";
import { runTrustCommand } from "./trust.js";
import { StartupSessionController } from "./startup-session-controller.js";

export type CliRenderOutcome =
  | { readonly kind: "quit"; readonly exitCode: 0 }
  | { readonly kind: "trust_denied"; readonly exitCode: 0 }
  | { readonly kind: "fatal"; readonly exitCode: 1 | 2 };

export type StartupRenderState =
  | { readonly kind: "startup"; readonly startup: StartupResult }
  | { readonly kind: "fatal"; readonly fatal: FatalState };

export interface CliRenderRequest {
  readonly surface: ConnectedSurface;
  readonly coreExecutable: string;
  readonly intent: LaunchIntent;
  readonly state: StartupRenderState;
  readonly cwd: string;
  readonly env: Readonly<Record<string, string | undefined>>;
  readonly stdoutIsTTY: boolean;
  readonly stdoutColorDepth: number | undefined;
  readonly clipboard: ClipboardAdapter;
}

export interface CliDependencies {
  readonly argv: readonly string[];
  readonly cwd: () => string;
  readonly env: Readonly<Record<string, string | undefined>>;
  readonly nodeVersion: string;
  readonly stdinIsTTY: boolean;
  readonly stdoutIsTTY: boolean;
  readonly stdoutColorDepth: number | undefined;
  readonly coreExecutable: string;
  readonly writeStdout: (value: string) => void;
  readonly writeStderr: (value: string) => void;
  readonly startSurface: (
    options: CoreLaunchOptions,
  ) => Promise<ConnectedSurface>;
  readonly startApplication: (
    surface: ConnectedSurface,
    intent: LaunchIntent,
  ) => Promise<StartupResult>;
  readonly renderApplication: (
    request: CliRenderRequest,
  ) => Promise<CliRenderOutcome>;
  readonly runHeadlessApplication?: (
    surface: ConnectedSurface,
    intent: HeadlessRunIntent,
    io: HeadlessIo,
  ) => Promise<HeadlessExitCode>;
  readonly closeHeadlessApplication?: (
    surface: ConnectedSurface,
  ) => Promise<boolean>;
  readonly runSkillApplication?: (
    surface: ConnectedSurface,
    intent: SkillCommandIntent,
    io: SkillCommandIo,
  ) => Promise<SkillCommandExitCode>;
  readonly closeSkillApplication?: (
    surface: ConnectedSurface,
  ) => Promise<boolean>;
  readonly confirmSkillRemoval?: (name: string) => Promise<boolean>;
}

export async function runCli(
  dependencies: CliDependencies = productionDependencies(),
): Promise<0 | 1 | 2 | 3 | 130> {
  let intent:
    | LaunchIntent
    | HeadlessRunIntent
    | SkillCommandIntent
    | TrustCommandIntent;
  try {
    const parsed = parseCliIntent(dependencies.argv);
    if (parsed.kind === "version") {
      dependencies.writeStdout(`${PRODUCT_VERSION}\n`);
      return 0;
    }
    if (parsed.kind === "help") {
      dependencies.writeStdout(CLI_HELP);
      return 0;
    }
    intent = parsed;
    assertSupportedNode(dependencies.nodeVersion);
    if (
      intent.kind !== "run" &&
      intent.kind !== "skills" &&
      intent.kind !== "trust"
    ) {
      assertInteractiveTerminal(
        dependencies.stdinIsTTY,
        dependencies.stdoutIsTTY,
      );
    }
    if (
      intent.kind === "skills" &&
      intent.action === "remove" &&
      !intent.yes &&
      !dependencies.stdinIsTTY
    ) {
      throw new LaunchArgumentError(
        "awesome skills remove requires --yes when stdin is not a TTY.",
      );
    }
  } catch (error) {
    if (
      error instanceof LaunchArgumentError ||
      error instanceof RuntimeCheckError
    ) {
      dependencies.writeStderr(`${error.message}\n`);
      return 2;
    }
    throw error;
  }

  if (intent.kind === "skills" && intent.action === "remove" && !intent.yes) {
    let confirmed: boolean;
    try {
      confirmed = await (
        dependencies.confirmSkillRemoval ?? confirmSkillRemoval
      )(intent.name);
    } catch {
      dependencies.writeStderr("Unable to read Skill removal confirmation.\n");
      return 1;
    }
    if (!confirmed) {
      dependencies.writeStdout("Skill removal cancelled.\n");
      return 0;
    }
  }

  const cwd = dependencies.cwd();
  let surface: ConnectedSurface;
  try {
    surface = await dependencies.startSurface({
      executable: dependencies.coreExecutable,
      cwd,
      env: dependencies.env,
    });
  } catch (error) {
    if (error instanceof CoreSpawnError) {
      dependencies.writeStderr(
        "Awesome Core could not be started. Reinstall AWESOME and try again.\n",
      );
      return 2;
    }
    dependencies.writeStderr("Unable to start the Awesome Core process.\n");
    return 1;
  }

  if (intent.kind === "run") {
    const stdout: string[] = [];
    const stderr: string[] = [];
    let exitCode: HeadlessExitCode;
    try {
      exitCode = await (dependencies.runHeadlessApplication ?? runHeadless)(
        surface,
        intent,
        {
          writeStdout: (value) => stdout.push(value),
          writeStderr: (value) => stderr.push(value),
        },
      );
    } catch {
      stderr.push("The headless run failed unexpectedly.\n");
      exitCode = 1;
    }
    const closed = await (
      dependencies.closeHeadlessApplication ?? closeHeadlessSurface
    )(surface);
    if (!closed) {
      stderr.push("Awesome Core did not shut down cleanly.\n");
      if (exitCode === 0) exitCode = 1;
    }
    if (exitCode === 0) {
      for (const value of stdout) dependencies.writeStdout(value);
    }
    for (const value of stderr) dependencies.writeStderr(value);
    return exitCode;
  }

  if (intent.kind === "skills" || intent.kind === "trust") {
    const stdout: string[] = [];
    const stderr: string[] = [];
    let exitCode: SkillCommandExitCode;
    try {
      const io = {
        writeStdout: (value: string) => stdout.push(value),
        writeStderr: (value: string) => stderr.push(value),
      };
      exitCode =
        intent.kind === "trust"
          ? await runTrustCommand(surface, intent, io)
          : await (dependencies.runSkillApplication ?? runSkillCommand)(
              surface,
              intent,
              io,
            );
    } catch {
      stderr.push(
        intent.kind === "trust"
          ? "Trust management failed. Run awesome trust status again.\n"
          : "The Skill command failed unexpectedly.\n",
      );
      exitCode = 1;
    }
    let closed = false;
    try {
      closed = await (
        (intent.kind === "trust"
          ? dependencies.closeHeadlessApplication
          : dependencies.closeSkillApplication) ?? closeHeadlessSurface
      )(surface);
    } catch {
      // Report the bounded public shutdown diagnostic below.
    }
    if (!closed) {
      if (
        exitCode === 0 &&
        intent.action !== "list" &&
        intent.action !== "status"
      ) {
        for (const value of stdout) stderr.push(value);
      }
      stderr.push("Awesome Core did not shut down cleanly.\n");
      exitCode = 1;
    }
    if (exitCode === 0) {
      for (const value of stdout) dependencies.writeStdout(value);
    }
    for (const value of stderr) dependencies.writeStderr(value);
    return exitCode;
  }

  let state: StartupRenderState;
  try {
    state = {
      kind: "startup",
      startup: await dependencies.startApplication(surface, intent),
    };
  } catch (error) {
    const classified = toFatalState(error, surface.session);
    state = {
      kind: "fatal",
      fatal: classified ?? {
        kind: "render",
        message: "The terminal interface failed unexpectedly.",
      },
    };
  }
  try {
    const outcome = await dependencies.renderApplication({
      surface,
      coreExecutable: dependencies.coreExecutable,
      intent,
      state,
      cwd,
      env: dependencies.env,
      stdoutIsTTY: dependencies.stdoutIsTTY,
      stdoutColorDepth: dependencies.stdoutColorDepth,
      clipboard: createClipboardAdapter(),
    });
    return outcome.exitCode;
  } catch {
    await surface.close().catch(() => undefined);
    dependencies.writeStderr("The terminal interface failed unexpectedly.\n");
    return 1;
  }
}

export interface HeadlessCloseOptions {
  readonly gracefulTimeoutMs?: number;
  readonly totalTimeoutMs?: number;
}

export async function closeHeadlessSurface(
  surface: ConnectedSurface,
  options: HeadlessCloseOptions = {},
): Promise<boolean> {
  const gracefulTimeoutMs = boundedTimeout(options.gracefulTimeoutMs, 5_000);
  const totalTimeoutMs = Math.max(
    gracefulTimeoutMs,
    boundedTimeout(options.totalTimeoutMs, 10_000),
  );
  const deadline = Date.now() + totalTimeoutMs;
  const close = settledCall(() => surface.close());
  const exited = settled(surface.session.exit);
  const graceful = await within(
    Promise.all([close, exited]).then((results) => results.every(Boolean)),
    Math.min(gracefulTimeoutMs, totalTimeoutMs),
  );
  if (graceful === true) return true;

  const terminated = settledCall(() => surface.session.terminate());
  const forced = await within(
    Promise.all([terminated, exited]).then((results) => results.every(Boolean)),
    Math.max(1, deadline - Date.now()),
  );
  return forced === true;
}

async function settled<Value>(promise: Promise<Value>): Promise<boolean> {
  return await promise.then(
    () => true,
    () => false,
  );
}

async function settledCall<Value>(
  operation: () => Promise<Value>,
): Promise<boolean> {
  return await settled(Promise.resolve().then(operation));
}

async function within<Value>(
  promise: Promise<Value>,
  timeoutMs: number,
): Promise<Value | undefined> {
  let timeout: ReturnType<typeof setTimeout> | undefined;
  const result = await Promise.race([
    promise,
    new Promise<undefined>((resolve) => {
      timeout = setTimeout(() => resolve(undefined), timeoutMs);
    }),
  ]);
  if (timeout) clearTimeout(timeout);
  return result;
}

function boundedTimeout(value: number | undefined, fallback: number): number {
  return value !== undefined && Number.isFinite(value) && value >= 1
    ? Math.min(Math.floor(value), 30_000)
    : fallback;
}

function productionDependencies(): CliDependencies {
  return {
    argv: process.argv.slice(2),
    cwd: () => process.cwd(),
    env: process.env,
    nodeVersion: process.versions.node,
    stdinIsTTY: process.stdin.isTTY === true,
    stdoutIsTTY: process.stdout.isTTY === true,
    stdoutColorDepth:
      typeof process.stdout.getColorDepth === "function"
        ? process.stdout.getColorDepth()
        : undefined,
    coreExecutable: resolveCoreExecutable(process.env),
    writeStdout: (value) => process.stdout.write(value),
    writeStderr: (value) => process.stderr.write(value),
    startSurface: connectSurface,
    startApplication: beginStartup,
    renderApplication: renderInkApplication,
  };
}

async function renderInkApplication(
  request: CliRenderRequest,
): Promise<CliRenderOutcome> {
  const awesomeHome = resolveAwesomeHome({ environ: request.env });
  const loaded = await loadPreferences(awesomeHome);
  let instance: Instance | undefined;
  let settled = false;
  let cleanupPromise: Promise<void> | undefined;
  return await new Promise<CliRenderOutcome>((resolve, reject) => {
    const cleanupTerminal = () => {
      cleanupPromise ??= unmountInkApplication(instance);
      return cleanupPromise;
    };
    const finish = (outcome: CliRenderOutcome) => {
      if (settled) return;
      settled = true;
      void cleanupTerminal().then(() => resolve(outcome), reject);
    };
    const fail = (error: unknown) => {
      if (settled) return;
      settled = true;
      void cleanupTerminal().then(() => reject(error), reject);
    };
    instance = render(
      <CliApplication
        {...request}
        awesomeHome={awesomeHome}
        initialTheme={loaded.preferences.theme}
        {...(loaded.warnings[0]?.message
          ? { preferenceWarning: loaded.warnings[0].message }
          : {})}
        onFinish={finish}
        onFailure={fail}
        cleanupTerminal={cleanupTerminal}
        flushCurrentFrame={() => flushCurrentInkFrame(instance)}
        resetCurrentFrame={() => clearCurrentInkFrame(instance)}
      />,
      { exitOnCtrlC: false },
    );
  });
}

type CliApplicationProps = CliRenderRequest & {
  readonly awesomeHome: string;
  readonly initialTheme: ThemePreference;
  readonly preferenceWarning?: string;
  readonly onFinish: (outcome: CliRenderOutcome) => void;
  readonly onFailure: (error: unknown) => void;
  readonly cleanupTerminal: () => Promise<void>;
  readonly flushCurrentFrame: () => Promise<void>;
  readonly resetCurrentFrame: () => void;
};

function CliApplication(props: CliApplicationProps) {
  if (props.state.kind === "fatal") {
    return <StartupFatalApplication {...props} state={props.state} />;
  }
  return <RunningCliApplication {...props} state={props.state} />;
}

function StartupFatalApplication({
  surface,
  state,
  env,
  stdoutIsTTY,
  stdoutColorDepth,
  initialTheme,
  onFinish,
}: CliApplicationProps & {
  readonly state: Extract<StartupRenderState, { kind: "fatal" }>;
}) {
  const initial = initialTerminalUiState();
  const terminal = useTerminalUi({
    ...initial,
    mode: { kind: "fatal", selected: 0 },
  });
  const theme = resolveTheme(
    initialTheme,
    detectColorCapability(env, stdoutIsTTY, stdoutColorDepth),
  );
  const quit = useCallback(() => {
    void surface
      .close()
      .catch(() => undefined)
      .then(() => onFinish({ kind: "fatal", exitCode: 1 }));
  }, [onFinish, surface]);
  const handleInput = useCallback(
    (input: string, key: TerminalKey) => {
      const routed = routeTerminalKey(terminal.current.current, input, key);
      if (!routed) return;
      if (routed.type === "selection.confirm") {
        quit();
        return;
      }
      if (routed.type === "lifecycle.evaluate") quit();
    },
    [quit, terminal.current],
  );
  return (
    <ThemeProvider value={theme}>
      <TerminalInput onInput={handleInput} />
      <FatalScreen
        fatal={state.fatal}
        selected={
          terminal.state.mode.kind === "fatal"
            ? terminal.state.mode.selected
            : 0
        }
        startup
      />
    </ThemeProvider>
  );
}

function RunningCliApplication({
  surface: initialSurface,
  coreExecutable,
  intent,
  state: { startup: initialStartup },
  cwd,
  env,
  stdoutIsTTY,
  stdoutColorDepth,
  clipboard,
  awesomeHome,
  initialTheme,
  preferenceWarning,
  onFinish,
  onFailure,
  cleanupTerminal,
  flushCurrentFrame,
  resetCurrentFrame,
}: CliApplicationProps & {
  readonly state: Extract<StartupRenderState, { kind: "startup" }>;
}) {
  const [surface, setSurface] = useState(initialSurface);
  const [startup, setStartup] = useState(initialStartup);
  const terminal = useTerminalUi(initialStartupUi(initialStartup));
  const terminalUi = terminal.state;
  const terminalUiRef = terminal.current;
  const dispatchTerminal = terminal.dispatch;
  const [themePreference, setThemePreference] = useState(initialTheme);
  const [fatal, setFatal] = useState<FatalState>();
  const [reconnecting, setReconnecting] = useState(false);
  const [exiting, setExiting] = useState(false);
  const state = useSyncExternalStore(
    surface.store.subscribe,
    surface.store.getState,
    surface.store.getState,
  );
  const theme = resolveTheme(
    themePreference,
    detectColorCapability(env, stdoutIsTTY, stdoutColorDepth),
  );
  const cancellation = useMemo(
    () =>
      new CancellationController({
        getState: surface.store.getState,
        subscribe: surface.store.subscribe,
        request: (params) => surface.request("operation.cancel", params),
      }),
    [surface],
  );
  const cancellationSnapshot = useSyncExternalStore(
    cancellation.subscribe,
    cancellation.snapshot,
    cancellation.snapshot,
  );
  const interactions = useMemo(
    () =>
      new InteractionController({
        getState: surface.store.getState,
        subscribe: surface.store.subscribe,
        request: (params) => surface.request("interaction.respond", params),
      }),
    [surface],
  );
  const commandController = useMemo(
    () => new CommandController(surface),
    [surface],
  );
  const startupSession = useMemo(
    () => new StartupSessionController(surface, intent),
    [intent, surface],
  );
  const exitController = useMemo(
    () =>
      new ExitController(surface.session, {
        disableInput: () => setExiting(true),
        flushTerminal: flushCurrentFrame,
        cleanupTerminal,
      }),
    [cleanupTerminal, flushCurrentFrame, surface],
  );
  const requestExit = useCallback(
    async (reason: ExitReason) => {
      try {
        const outcome = await exitController.requestExit(reason);
        onFinish({
          kind: reason === "trust_denied" ? "trust_denied" : "quit",
          exitCode: outcome.exitCode,
        });
        return outcome;
      } catch (error) {
        onFailure(error);
        throw error;
      }
    },
    [exitController, onFailure, onFinish],
  );
  const localCommands = useMemo(
    () =>
      new LocalCommandService({
        clipboard,
        getThread: () => surface.store.getState().thread,
        getTheme: () => themePreference,
        setTheme: setThemePreference,
        saveTheme: async (selected) =>
          await savePreferences(awesomeHome, {
            schema_version: UI_PREFERENCES_CURRENT,
            theme: selected,
          }),
      }),
    [awesomeHome, clipboard, surface, themePreference],
  );
  const reconnectController = useMemo(
    () =>
      new ReconnectController({
        executable: coreExecutable,
        env,
        committedBlocks: () =>
          surface.store.getState().committed_transcript ?? [],
      }),
    [coreExecutable, env, surface],
  );

  if (!fatal && state.core_exit) {
    const classified = toFatalState(
      { ...state.core_exit, shutdown_requested: false },
      surface.session,
    );
    if (classified) queueMicrotask(() => setFatal(classified));
  }

  const renderFailure =
    fatal ??
    (state.fatal
      ? toFatalState(new RenderFailure(state.fatal.message), surface.session)
      : undefined);

  useEffect(() => {
    const mode = startupUiMode(startup, renderFailure !== undefined);
    if (mode && !sameStartupMode(terminalUi.mode, mode)) {
      dispatchTerminal({ type: "mode.open", mode });
    }
  }, [dispatchTerminal, renderFailure, startup, terminalUi.mode]);

  const submitStartupTrust = useCallback(
    (decision: "trust" | "deny") => {
      if (startup.kind !== "trust_required") return;
      dispatchTerminal({ type: "mode.trust.submitting", submitting: true });
      void startupSession
        .respondTrust(startup, decision)
        .then((outcome) => {
          if (outcome.kind === "exit") {
            void requestExit(outcome.reason);
          } else {
            setStartup(outcome.startup);
          }
        })
        .catch((error: unknown) => {
          dispatchTerminal({
            type: "mode.trust.submitting",
            submitting: false,
          });
          dispatchTerminal({
            type: "mode.trust.message",
            message: error instanceof Error ? error.message : "Trust failed.",
          });
        });
    },
    [dispatchTerminal, requestExit, startup, startupSession],
  );

  const submitStartupStateReset = useCallback(
    (decision: "reset_state" | "deny") => {
      if (startup.kind !== "state_reset_required") return;
      dispatchTerminal({
        type: "mode.state_reset.submitting",
        submitting: true,
      });
      void startupSession
        .respondStateReset(startup, decision)
        .then((outcome) => {
          if (outcome.kind === "exit") {
            void requestExit(outcome.reason);
          } else {
            setStartup(outcome.startup);
          }
        })
        .catch((error: unknown) => {
          dispatchTerminal({
            type: "mode.state_reset.submitting",
            submitting: false,
          });
          dispatchTerminal({
            type: "mode.state_reset.message",
            message:
              error instanceof Error ? error.message : "State reset failed.",
          });
        });
    },
    [dispatchTerminal, requestExit, startup, startupSession],
  );

  const reconnectSurface = useCallback(async () => {
    if (reconnecting) return;
    const threadId = surface.store.getState().application?.current_thread_id;
    if (!threadId) {
      setFatal({
        kind: "protocol",
        message: "Reconnect requires an active Thread.",
        diagnosticCode: "thread_not_selected",
      });
      return;
    }
    setReconnecting(true);
    try {
      await reconnectAndReplaceSurface(
        surface,
        reconnectController,
        { cwd, threadId },
        setSurface,
      );
      setFatal(undefined);
      dispatchTerminal({ type: "mode.cancel" });
    } catch (error) {
      const classified = toFatalState(error, surface.session);
      setFatal(
        classified ?? {
          kind: "render",
          message: "Reconnect failed unexpectedly.",
        },
      );
    } finally {
      setReconnecting(false);
    }
  }, [cwd, dispatchTerminal, reconnectController, reconnecting, surface]);

  const handleStartupInput = useCallback(
    (input: string, key: TerminalKey) => {
      const routed = routeTerminalKey(terminalUiRef.current, input, key);
      if (!routed) return;
      if (routed.type === "selection.move") {
        dispatchTerminal({ type: "mode.select", delta: routed.delta });
        return;
      }
      if (routed.type === "selection.set") {
        dispatchTerminal({ type: "mode.set", selected: routed.selected });
        return;
      }
      if (routed.type === "trust.deny") {
        submitStartupTrust("deny");
        return;
      }
      if (routed.type === "state_reset.deny") {
        submitStartupStateReset("deny");
        return;
      }
      if (routed.type !== "selection.confirm") return;
      const mode = terminalUiRef.current.mode;
      if (mode.kind === "fatal") {
        void executeFatalRecoverySelection(mode.selected, {
          reconnect: reconnectSurface,
          quit: async () => {
            await requestExit("quit_command");
          },
        });
        return;
      }
      if (
        mode.kind === "state_reset" &&
        startup.kind === "state_reset_required"
      ) {
        submitStartupStateReset(stateResetDecision(mode.selected));
        return;
      }
      if (
        mode.kind === "workspace_trust" &&
        startup.kind === "trust_required"
      ) {
        submitStartupTrust(mode.selected === 0 ? "trust" : "deny");
        return;
      }
      if (
        mode.kind === "picker" &&
        mode.owner.kind === "thread" &&
        startup.kind === "ready" &&
        startup.thread.kind === "selection_required"
      ) {
        const threadId = mode.selection.options[mode.selected]?.value;
        if (!threadId) return;
        void startupSession.selectThread(startup, threadId).then(setStartup);
      }
    },
    [
      dispatchTerminal,
      requestExit,
      reconnectSurface,
      startup,
      startupSession,
      submitStartupStateReset,
      submitStartupTrust,
      terminalUiRef,
    ],
  );

  const startupInputActive =
    !exiting &&
    (renderFailure !== undefined ||
      startup.kind === "state_reset_required" ||
      startup.kind === "trust_required" ||
      (startup.kind === "ready" &&
        startup.thread.kind === "selection_required"));

  return (
    <ThemeProvider value={theme}>
      <AppErrorBoundary
        fallback={null}
        onError={(error) => {
          const classified = toFatalState(error, surface.session);
          if (classified) setFatal(classified);
        }}
      >
        {startupInputActive ? (
          <TerminalInput onInput={handleStartupInput} />
        ) : null}
        {renderFailure ? (
          <FatalScreen
            fatal={renderFailure}
            disabled={reconnecting}
            selected={
              terminalUi.mode.kind === "fatal" ? terminalUi.mode.selected : 0
            }
          />
        ) : startup.kind === "state_reset_required" ? (
          <StateResetPrompt
            selected={
              terminalUi.mode.kind === "state_reset"
                ? terminalUi.mode.selected
                : 0
            }
            submitting={
              terminalUi.mode.kind === "state_reset"
                ? terminalUi.mode.submitting
                : false
            }
            {...(terminalUi.mode.kind === "state_reset" &&
            terminalUi.mode.message !== undefined
              ? { message: terminalUi.mode.message }
              : {})}
          />
        ) : startup.kind === "trust_required" ? (
          <TrustPrompt
            workspacePath={startup.workspacePath}
            selected={
              terminalUi.mode.kind === "workspace_trust"
                ? terminalUi.mode.selected
                : 0
            }
            submitting={
              terminalUi.mode.kind === "workspace_trust"
                ? terminalUi.mode.submitting
                : false
            }
            {...(terminalUi.mode.kind === "workspace_trust" &&
            terminalUi.mode.message !== undefined
              ? { message: terminalUi.mode.message }
              : {})}
          />
        ) : startup.kind === "denied" ? null : startup.thread.kind ===
          "selection_required" ? (
          <Picker
            selected={
              terminalUi.mode.kind === "picker" ? terminalUi.mode.selected : 0
            }
            selection={startup.thread.selection}
          />
        ) : (
          <App
            store={surface.store}
            controller={commandController}
            reportFatal={(error) => {
              const classified = toFatalState(error, surface.session);
              if (classified) setFatal(classified);
            }}
            localCommands={localCommands}
            cancellation={cancellationSnapshot}
            lifecycle={{
              cancelActiveOperation: () => cancellation.cancelActiveOperation(),
              resetThreadScope: () => {
                cancellation.reset();
                interactions.reset();
              },
              requestExit,
            }}
            interactionResponder={interactions}
            providerSetupRequired={startup.readiness === "diagnostics_ready"}
            {...(preferenceWarning
              ? { startupWarning: preferenceWarning }
              : {})}
            resetCurrentFrame={resetCurrentFrame}
            exiting={exiting}
            welcome={{
              version: PRODUCT_VERSION,
              workspacePath: startup.application.workspace.display_path,
              thread:
                intent.kind === "new"
                  ? { kind: "new" }
                  : {
                      kind: "resumed",
                      title: startup.thread.thread.view.thread.title,
                    },
              model:
                startup.application.model_identity?.effective_model ??
                "model not configured",
              thinkingEnabled: startup.application.thinking_enabled,
              localMemoryEnabled: memoryEnabled(
                startup.application.memory_status,
                "local",
              ),
              mem0Enabled: memoryEnabled(
                startup.application.memory_status,
                "mem0",
              ),
              permissionMode: startup.application.permission_mode,
              workspaceInstructionDiagnostic:
                startup.application.workspace_instruction_diagnostic ?? null,
              theme,
            }}
          />
        )}
      </AppErrorBoundary>
    </ThemeProvider>
  );
}

export function clearCurrentInkFrame(
  instance: Pick<Instance, "clear"> | undefined,
): void {
  instance?.clear();
}

export async function flushCurrentInkFrame(
  instance: Pick<Instance, "waitUntilRenderFlush"> | undefined,
): Promise<void> {
  await instance?.waitUntilRenderFlush();
}

export async function unmountInkApplication(
  instance: Pick<Instance, "unmount" | "waitUntilExit"> | undefined,
): Promise<void> {
  if (!instance) return;
  instance.unmount();
  await instance.waitUntilExit();
}

export async function executeFatalRecoverySelection(
  selected: number,
  actions: {
    readonly reconnect: () => Promise<void>;
    readonly quit: () => Promise<void>;
  },
): Promise<void> {
  if (selected === 0) {
    await actions.reconnect();
    return;
  }
  await actions.quit();
}

export async function reconnectAndReplaceSurface(
  current: Pick<ConnectedSurface, "close">,
  recovery: Pick<ReconnectController, "reconnect">,
  context: ReconnectContext,
  replace: (surface: ConnectedSurface) => void,
): Promise<ConnectedSurface> {
  const connected = await recovery.reconnect(context);
  try {
    await current.close();
  } catch (error) {
    await connected.close();
    throw error;
  }
  replace(connected);
  return connected;
}

function memoryEnabled(
  status: Readonly<Record<string, unknown>>,
  key: string,
): boolean {
  const value = status[key];
  if (typeof value === "boolean") return value;
  if (typeof value === "object" && value !== null && "enabled" in value) {
    return value.enabled === true;
  }
  return false;
}

export type { SurfaceStore };

function initialStartupUi(startup: StartupResult): TerminalUiState {
  const state = initialTerminalUiState();
  const mode = startupUiMode(startup, false);
  return mode ? { ...state, mode } : state;
}

function startupUiMode(
  startup: StartupResult,
  fatal: boolean,
): Exclude<UiMode, { kind: "composer" }> | undefined {
  if (fatal) return { kind: "fatal", selected: 0 };
  if (startup.kind === "state_reset_required") {
    return {
      kind: "state_reset",
      selected: 0,
      submitting: false,
    };
  }
  if (startup.kind === "trust_required") {
    return {
      kind: "workspace_trust",
      workspacePath: startup.workspacePath,
      selected: 0,
      submitting: false,
    };
  }
  if (
    startup.kind === "ready" &&
    startup.thread.kind === "selection_required"
  ) {
    return {
      kind: "picker",
      owner: { kind: "thread" },
      selection: startup.thread.selection,
      selected: Math.max(
        0,
        startup.thread.selection.options.findIndex((option) => option.selected),
      ),
      blocking: true,
    };
  }
  return undefined;
}

function sameStartupMode(current: UiMode, next: UiMode): boolean {
  if (current.kind !== next.kind) return false;
  if (current.kind === "state_reset" && next.kind === "state_reset") {
    return true;
  }
  if (current.kind === "workspace_trust" && next.kind === "workspace_trust") {
    return current.workspacePath === next.workspacePath;
  }
  if (current.kind === "picker" && next.kind === "picker") {
    return current.owner.kind === next.owner.kind;
  }
  return current.kind === "fatal" && next.kind === "fatal";
}
