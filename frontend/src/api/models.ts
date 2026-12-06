// Model pickers: Ollama's local models and the CLIs' model catalog.
import type { AgentKind, Effort } from "./agents";
import { request } from "./client";

/** A model installed in Ollama (GET /api/local/models). */
export interface LocalModel {
  name: string;
  size: number | null;
  parameter_size: string | null;
  quantization: string | null;
  context_length: number | null;
  tools: boolean | null;
  thinking: boolean | null;
  vision?: boolean | null;
}

export interface LocalModels {
  url: string;
  available: boolean;
  models: LocalModel[];
  // What a session gets when it names no model.
  default: string | null;
  error: string | null;
}

// Offline fallback for the model pickers, used only when GET /api/models fails.
// The "Default" choice (the CLI's own default) is added by the picker itself.
export const MODELS: Partial<Record<AgentKind, string[]>> = {
  claude: ["claude-fable-5-2", "claude-opus-5-5", "claude-sonnet-5-5", "claude-haiku-5-5"],
  codex: ["gpt-6.1-sol", "gpt-6-sol", "gpt-6-luna"],
};

/** One model a CLI accepts for --model (GET /api/models). */
export interface ModelOption {
  id: string;
  label: string;
  // Claude: aliases are "latest", full names "version"; Codex: "account" (from the account cache) or "version".
  group: "latest" | "version" | "account";
  // true = worked on this plan, false = the plan can't use it, null = not known yet.
  available: boolean | null;
  note: string | null;
  checked_at: string | null;
  // The reasoning efforts the model takes, lowest first (empty: none), and the CLI's default when known.
  efforts: Effort[];
  default_effort: Effort | null;
}

export type CatalogAgent = "claude" | "codex";

export interface ModelCatalog {
  claude: ModelOption[];
  codex: ModelOption[];
  codex_source: "account" | "builtin";
  // Last time "Check models" ran, per agent.
  checked_at: Partial<Record<CatalogAgent, string | null>>;
}

export const modelsApi = {
  localModels: () => request<LocalModels>("/local/models"),
  models: () => request<ModelCatalog>("/models"),
  // Sends a tiny prompt to each of the agent's models and waits (can take a few minutes).
  checkModels: (agent: CatalogAgent) =>
    request<ModelCatalog>("/models/check", { method: "POST", body: JSON.stringify({ agent }) }),
};
