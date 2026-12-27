import type { ProductError } from "../protocol/base.js";
import type {
  MethodName,
  MethodParams,
  MethodValue,
} from "../protocol/methods.js";
import { PROTOCOL_VERSION } from "../protocol/version.js";
import type { LaunchIntent } from "../cli/args.js";
import type { CommandOutcome, CommandSelection } from "../protocol/commands.js";
import {
  credentialConfigured,
  modelProviderCredentialStatus,
} from "../protocol/product-projections.js";
import type { SurfaceStore } from "../state/index.js";
import { PRODUCT_VERSION } from "../version.js";

interface StartupSurface {
  readonly store?: Pick<SurfaceStore, "dispatch"> &
    Partial<Pick<SurfaceStore, "getState">>;
  request<Method extends MethodName>(
    method: Method,
    params: MethodParams[Method],
  ): Promise<
    | { readonly ok: true; readonly value: MethodValue[Method] }
    | { readonly ok: false; readonly error: ProductError }
  >;
}

export const SAFE_DIAGNOSTIC_COMMANDS = [
  "config",
  "doctor",
  "model",
  "auth",
  "workspace",
  "help",
  "quit",
] as const;

export type StartupResult =
  | {
      readonly kind: "state_reset_required";
      readonly interactionId: string;
    }
  | {
      readonly kind: "trust_required";
      readonly interactionId: string;
      readonly workspacePath: string;
    }
  | { readonly kind: "denied" }
  | {
      readonly kind: "ready";
      readonly readiness: "agent_ready" | "diagnostics_ready";
      readonly application: MethodValue["application.getState"];
      readonly thread: StartupThreadResult;
      readonly diagnostic?: StartupDiagnostic;
      readonly safeCommands?: typeof SAFE_DIAGNOSTIC_COMMANDS;
    };

export interface StartupDiagnostic {
  readonly code: "configuration_invalid" | "provider_not_configured";
  readonly model: string;
  readonly environmentVariable?: string;
  readonly messages: readonly string[];
}

export type StartupThreadResult =
  | {
      readonly kind: "ready";
      readonly application: MethodValue["application.getState"];
      readonly thread: MethodValue["thread.read"];
    }
  | {
      readonly kind: "selection_required";
      readonly selection: CommandSelection;
    };

export class StartupError extends Error {
  constructor(
    message: string,
    readonly code: string,
  ) {
    super(message);
    this.name = "StartupError";
  }
}

export class StartupProductError extends StartupError {
  readonly code: ProductError["code"];
  readonly retryable: boolean;
  readonly data: ProductError["data"];

  constructor(error: ProductError) {
    super(error.message, error.code);
    this.name = "StartupProductError";
    this.code = error.code;
    this.retryable = error.retryable;
    this.data = error.data;
  }
}

export async function beginStartup(
  surface: StartupSurface,
  intent: LaunchIntent,
): Promise<StartupResult> {
  surface.store?.dispatch({ type: "connection.handshaking" });
  const initialized = await surface.request("initialize", {
    protocol_version: PROTOCOL_VERSION,
    client_name: "awesome",
    client_version: PRODUCT_VERSION,
  });
  if (!initialized.ok) throw productFailure(initialized.error);
  if (initialized.value.status === "state_reset_required") {
    if (!initialized.value.interaction_id) {
      throw new StartupError(
        "State reset response omitted its interaction identity",
        "interaction_missing",
      );
    }
    return {
      kind: "state_reset_required",
      interactionId: initialized.value.interaction_id,
    };
  }
  if (initialized.value.status === "trust_required") {
    surface.store?.dispatch({ type: "handshake.trust_required" });
    if (!initialized.value.interaction_id) {
      throw new StartupError(
        "Trust response omitted its interaction identity",
        "interaction_missing",
      );
    }
    const pending = surface.store?.getState?.().pending_interaction;
    return {
      kind: "trust_required",
      interactionId: initialized.value.interaction_id,
      workspacePath:
        pending?.interaction_kind === "workspace_trust" &&
        pending.interaction_id === initialized.value.interaction_id
          ? pending.target
          : initialized.value.workspace.display_path,
    };
  }

  surface.store?.dispatch({ type: "handshake.ready" });
  const application = await surface.request("application.getState", {});
  if (!application.ok) throw productFailure(application.error);
  surface.store?.dispatch({
    type: "hydrate.application",
    application: application.value,
  });
  const thread = await runStartup(surface, intent);
  const resolvedApplication =
    thread.kind === "ready" ? thread.application : application.value;
  const diagnostic = startupDiagnostic(resolvedApplication);
  return {
    kind: "ready",
    readiness: diagnostic ? "diagnostics_ready" : "agent_ready",
    application: resolvedApplication,
    thread,
    ...(diagnostic
      ? { diagnostic, safeCommands: SAFE_DIAGNOSTIC_COMMANDS }
      : {}),
  };
}

export async function respondStartupStateReset(
  surface: StartupSurface,
  intent: LaunchIntent,
  interactionId: string,
  decision: "reset_state" | "deny",
): Promise<StartupResult> {
  const response = await surface.request("interaction.respond", {
    interaction_id: interactionId,
    decision,
  });
  if (!response.ok) throw productFailure(response.error);
  if (!response.value.accepted) {
    if (response.value.error) throw productFailure(response.value.error);
    throw new StartupError(
      "State reset response was not accepted",
      "interaction_rejected",
    );
  }
  if (decision === "deny") {
    return { kind: "denied" };
  }
  return await beginStartup(surface, intent);
}

export async function respondStartupTrust(
  surface: StartupSurface,
  intent: LaunchIntent,
  interactionId: string,
  decision: "trust" | "deny",
): Promise<StartupResult> {
  const response = await surface.request("interaction.respond", {
    interaction_id: interactionId,
    decision,
  });
  if (!response.ok) throw productFailure(response.error);
  if (!response.value.accepted) {
    throw new StartupError(
      response.value.error?.message || "Trust response was not accepted",
      response.value.error?.code || "interaction_rejected",
    );
  }
  if (decision === "deny") {
    return { kind: "denied" };
  }
  return await beginStartup(surface, intent);
}

export async function runStartup(
  surface: StartupSurface,
  intent: LaunchIntent,
): Promise<StartupThreadResult> {
  switch (intent.kind) {
    case "new": {
      const selected = await createThread(surface);
      hydrateSurface(surface, selected);
      return selected;
    }
    case "continue": {
      const page = await surface.request("thread.list", { limit: 1 });
      if (!page.ok) throw productFailure(page.error);
      const recent = page.value.threads[0];
      const selected = recent
        ? await selectStartupThread(surface, recent.id)
        : await createThread(surface);
      hydrateSurface(surface, selected);
      return selected;
    }
    case "resume": {
      const selected = await selectStartupThread(surface, intent.threadId);
      hydrateSurface(surface, selected);
      return selected;
    }
    case "resume-picker": {
      let result: CommandOutcome;
      try {
        result = await executeCommand(surface, { name: "resume" });
      } catch (error) {
        if (
          error instanceof StartupError &&
          error.code === "thread_not_found"
        ) {
          const selected = await createThread(surface);
          hydrateSurface(surface, selected);
          return selected;
        }
        throw error;
      }
      if (
        result.kind === "interaction" &&
        result.interaction.kind === "selection"
      ) {
        return { kind: "selection_required", selection: result.interaction };
      }
      const selected = hydrateCommandThread(result);
      hydrateSurface(surface, selected);
      return selected;
    }
  }
}

export async function selectStartupThread(
  surface: StartupSurface,
  threadId: string,
): Promise<StartupThreadResult> {
  const result = await executeCommand(surface, {
    name: "resume",
    arguments: [threadId],
  });
  if (
    result.kind === "interaction" &&
    result.interaction.kind === "selection"
  ) {
    return { kind: "selection_required", selection: result.interaction };
  }
  return hydrateCommandThread(result);
}

async function createThread(
  surface: StartupSurface,
): Promise<StartupThreadResult> {
  return hydrateCommandThread(await executeCommand(surface, { name: "new" }));
}

async function executeCommand(
  surface: StartupSurface,
  params: MethodParams["command.execute"],
): Promise<CommandOutcome> {
  const response = await surface.request("command.execute", params);
  if (!response.ok) throw productFailure(response.error);
  if (response.value.kind === "error") {
    throw new StartupError(response.value.message, response.value.code);
  }
  return response.value;
}

function hydrateCommandThread(result: CommandOutcome): StartupThreadResult {
  if (result.kind !== "result" || result.payload.kind !== "thread_transition") {
    throw new StartupError(
      "Startup command did not select a Thread",
      "thread_not_selected",
    );
  }
  return {
    kind: "ready",
    application: result.payload.transition.application,
    thread: result.payload.transition.thread,
  };
}

function productFailure(error: ProductError): StartupProductError {
  return new StartupProductError(error);
}

function hydrateSurface(
  surface: StartupSurface,
  result: StartupThreadResult,
): void {
  if (result.kind === "ready") {
    surface.store?.dispatch({
      type: "hydrate.application",
      application: result.application,
    });
    surface.store?.dispatch({ type: "hydrate.thread", thread: result.thread });
  }
}

function startupDiagnostic(
  application: MethodValue["application.getState"],
): StartupDiagnostic | undefined {
  const model = application.model_identity?.effective_model ?? "";
  if (!application.configuration_valid) {
    return {
      code: "configuration_invalid",
      model,
      messages: application.configuration_diagnostics,
    };
  }
  if (
    model.length === 0 &&
    application.model_catalog.providers.every(
      (provider) =>
        !credentialConfigured(
          modelProviderCredentialStatus(application, provider),
        ),
    )
  ) {
    return {
      code: "provider_not_configured",
      model,
      messages: [],
    };
  }
  const provider = application.model_catalog.providers.find(
    (candidate) => candidate.id === application.model_identity?.provider,
  );
  const credential = provider
    ? modelProviderCredentialStatus(application, provider)
    : undefined;
  if (provider && !credentialConfigured(credential)) {
    return {
      code: "provider_not_configured",
      model,
      ...(credential
        ? { environmentVariable: credential.environment_variable }
        : {}),
      messages: [],
    };
  }
  return undefined;
}
