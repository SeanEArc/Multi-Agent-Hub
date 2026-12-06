// Hub settings, including the MCP tools each agent may run without asking.
import type { AccessLevel, AgentKind, Effort } from "./agents";
import { request } from "./client";
import type { ChainEntry, LimitPolicy } from "./sessions";

// Where the plan, subagents and changed files go: a card above the transcript, or a side panel.
export type ProgressLayout = "panel" | "split";

export interface HubSettings {
  default_chain: ChainEntry[];
  limit_policy: LimitPolicy;
  progress_layout: ProgressLayout;
  // The Ollama model local stints get when none is chosen; null: the first installed model with tools.
  local_model: string | null;
  // Off: a usage limit stops the session and waits; no other agent takes over.
  chaining_enabled: boolean;
  // What a new chat starts with; a null model is the CLI's default.
  default_agent: AgentKind;
  default_model: string | null;
  // The reasoning effort new Claude and Codex sessions start with.
  default_effort?: Effort;
  // The access level of sessions that don't pick one; null: HUB_ACCESS_LEVEL (Ask unless changed).
  default_access_level?: AccessLevel | null;
  // Read-only: what a session without its own level gets now (the default above, else HUB_ACCESS_LEVEL).
  resolved_access_level?: AccessLevel;
  // The MCP tools each agent may run without asking (revision 7 PR 3); empty by default.
  mcp_allowed_tools?: McpAllowList;
  // Read-only: each agent's last MCP tool list (null until a refresh or a Claude turn reported one).
  mcp_tools?: Partial<Record<McpAgent, McpToolList | null>>;
}

export type McpAgent = "claude" | "codex";

export interface McpToolRef {
  server: string;
  tool: string;
}

export type McpAllowList = Record<McpAgent, McpToolRef[]>;

export interface McpTool {
  name: string;
  // False when the server's or tool's name can't go on a command line; `reason` says why.
  allowable: boolean;
  reason: string | null;
}

export interface McpServer {
  name: string;
  status: string | null;
  tools: McpTool[];
}

export interface McpToolList {
  servers: McpServer[];
}

export const settingsApi = {
  getSettings: () => request<HubSettings>("/settings"),
  // Starts the agent's CLI for a moment (no model turn) and returns its MCP servers and tools.
  refreshMcpTools: (agent: McpAgent) =>
    request<McpToolList>(`/settings/mcp-tools/${agent}/refresh`, { method: "POST" }),
  putSettings: (body: HubSettings) => request<HubSettings>("/settings", { method: "PUT", body: JSON.stringify(body) }),
};
