// Types and calls for the FastAPI backend (see backend/app/api/sessions.py).
import type { Attachment } from "../lib/attachments";
import { apiFetch } from "../lib/connection";
import type { PlanItem } from "../lib/progress";

export type SessionStatus =
  | "ready"
  | "working"
  | "handing_off"
  | "waiting_for_input"
  | "waiting_for_approval"
  | "completed"
  | "failed";

export type AgentKind = "claude" | "codex" | "ollama";

export const AGENT_NAMES: Record<AgentKind, string> = {
  claude: "Claude Code",
  codex: "Codex",
  ollama: "Local model",
};

export const SHORT_NAMES: Record<AgentKind, string> = {
  claude: "Claude",
  codex: "Codex",
  ollama: "Local model",
};

/** "Claude (opus)" or "Codex (gpt-6.1-sol)": the current agent and the model it uses. */
export function agentLabel(session: AgentSession): string {
  return `${SHORT_NAMES[session.agent]} (${sessionModel(session)})`;
}

/** The model the session's agent runs: the one it reported, the one asked for, or "default". */
export function sessionModel(session: AgentSession): string {
  return session.reported_model ?? session.model ?? "default";
}

// Agents the backend can run. The local model also needs Ollama running (see api.localModels).
export const AVAILABLE_AGENTS: AgentKind[] = ["claude", "codex", "ollama"];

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

/** Reasoning effort passed to the CLI (Claude's --effort, Codex's model_reasoning_effort); null is the CLI's default. */
export type Effort = "low" | "medium" | "high" | "xhigh" | "max";
export const EFFORTS: Effort[] = ["low", "medium", "high", "xhigh", "max"];
export const EFFORT_NAMES: Record<Effort, string> = {
  low: "Low",
  medium: "Medium",
  high: "High",
  xhigh: "Extra high",
  max: "Max",
};
/** Codex offers four levels and calls the lowest one Light. */
export const CODEX_EFFORTS: Effort[] = ["low", "medium", "high", "xhigh"];

/** The levels an agent's pickers offer when the model list doesn't say. */
export function effortsFor(agent: string): Effort[] {
  return agent === "codex" ? [...CODEX_EFFORTS] : [...EFFORTS];
}

/** An effort's name as the agent's own app shows it. */
export function effortName(agent: string, effort: Effort): string {
  return agent === "codex" && effort === "low" ? "Light" : EFFORT_NAMES[effort];
}

export type CatalogAgent = "claude" | "codex";

export interface ModelCatalog {
  claude: ModelOption[];
  codex: ModelOption[];
  codex_source: "account" | "builtin";
  // Last time "Check models" ran, per agent.
  checked_at: Partial<Record<CatalogAgent, string | null>>;
}

/** What a session's agents may do without asking (revision 7; backend AccessLevel). */
export type AccessLevel = "project" | "ask" | "auto" | "full";
export const ACCESS_LEVELS: { level: AccessLevel; name: string; description: string }[] = [
  { level: "project", name: "Project", description: "Only this folder; anything else is refused." },
  { level: "ask", name: "Ask", description: "Asks you before anything outside the folder." },
  { level: "auto", name: "Auto", description: "The agent's own reviewer decides; asks only when it blocks." },
  { level: "full", name: "Full access", description: "No restrictions." },
];

export function accessName(level: AccessLevel): string {
  return ACCESS_LEVELS.find((l) => l.level === level)?.name ?? level;
}

/** An answer to an approval card (POST /sessions/{id}/approvals/{approval_id}). */
export type ApprovalDecision = "allow" | "allow_session" | "deny";

export type StintReason = "new" | "limit" | "manual" | "delegation";
export type LimitPolicy = "auto" | "ask";

export interface ChainEntry {
  agent: AgentKind;
  model: string | null;
}

/** One agent's turn at a session, from when it took over until the next agent did. */
export interface Stint {
  id: number;
  seq: number;
  agent: AgentKind;
  model: string | null;
  effort?: Effort | null;
  native_session_id: string | null;
  reason: StintReason;
  parent_stint_id: number | null;
  started_at: string;
  ended_at: string | null;
}

export interface StintDetail extends Stint {
  brief: string | null;
}

/** A git worktree the hub made for a session: its own folder on its own branch. */
export interface Worktree {
  id: number;
  stint_id: number | null;
  repo_path: string;
  path: string;
  // The project folder relative to the repository's top level ("" at the top level).
  subdir: string;
  branch: string;
  base_commit: string;
  status: "active" | "removed";
  created_at: string;
  removed_at: string | null;
}

export interface AgentSession {
  id: string;
  title: string;
  // Where the agents run. For a chat, an empty folder the hub made for it.
  project_path: string;
  // Created without a project folder.
  chat: boolean;
  // The current stint's agent, model and native session id.
  agent: AgentKind;
  model: string | null;
  // The current agent's reasoning effort (null: the CLI's default).
  effort?: Effort | null;
  status: SessionStatus;
  native_session_id: string | null;
  // The model the current agent said it used; names a default model (model is null).
  reported_model: string | null;
  // null means the defaults in HubSettings.
  chain: ChainEntry[] | null;
  limit_policy: LimitPolicy | null;
  // As stored (null: the Settings default), and the level the current agent actually runs at (the local model: always
  // Project). Missing from older backends.
  access_level?: AccessLevel | null;
  effective_access_level?: AccessLevel;
  stints: Stint[];
  // null when the session runs in the project folder itself.
  worktree: Worktree | null;
  // The latest activity in the main conversation (not usage reports or subagent steps).
  last_event: SessionEvent | null;
  // Subagents started this turn that haven't reported back (only while working).
  running_subagents: RunningSubagent[];
  // The current agent's latest plan; null until it writes one.
  plan: PlanItem[] | null;
  // The user's first message (clipped); null before the session starts.
  task: string | null;
  // The latest summary an agent wrote.
  summary: AgentSummary | null;
  created_at: string;
  updated_at: string;
}

/** A summary an agent wrote on request, in a one-off call outside the session's conversation. */
export interface AgentSummary {
  id: number;
  agent: AgentKind;
  model: string | null;
  text: string;
  // Its first line, for the dashboard.
  headline: string;
  tokens: number | null;
  // The agent asked first, when it was out of usage or unavailable and the next in the chain wrote it.
  fallback_from: AgentKind | null;
  created_at: string;
  // A turn started after it was written.
  outdated: boolean;
}

/** What the summary panel needs besides the events. */
export interface SessionSummary {
  // null when the folder isn't a git repository or the worktree was removed.
  git: { status: string; diff_stat: string } | null;
  summary: AgentSummary | null;
  summarizing: boolean;
}

/** Where the session's agents work: its worktree (plus the project's subfolder), or the project folder. */
export function workdir(session: AgentSession): string {
  const wt = session.worktree;
  if (!wt) return session.project_path;
  return wt.subdir ? `${wt.path}\\${wt.subdir.replaceAll("/", "\\")}` : wt.path;
}

/** An agent's latest plan usage windows, reported in any session. */
export interface AgentUsage {
  status: string | null;
  windows: Record<string, Record<string, any>>;
  plan_type: string | null;
  reported_at: string;
}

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

/** Fields of a session that can change after it is created; null means the Settings default. */
export interface SessionUpdate {
  title?: string;
  limit_policy?: LimitPolicy | null;
  chain?: ChainEntry[] | null;
  // Used from the current agent's next turn on.
  effort?: Effort | null;
  // Used from the next turn on.
  access_level?: AccessLevel | null;
}

export interface HandoffRequest {
  agent: AgentKind;
  model: string | null;
  effort?: Effort | null;
  // Not sent with wait.
  note?: string | null;
  // false: the new agent starts clean, without a brief of the conversation.
  brief?: boolean;
  // With brief false: still pass the user's own earlier messages (not the agents' replies).
  messages?: boolean;
  // true: no turn starts; the new agent waits for the user's next message.
  wait?: boolean;
}

export interface RunningSubagent {
  tool_use_id: string;
  kind: string;
  description: string;
  started_at: string;
  // Its message and tool call count, and the latest one.
  steps: number;
  last_step: SessionEvent | null;
}

export interface SessionEvent {
  id: number;
  session_id: string;
  stint_id: number | null;
  agent: AgentKind;
  type: string;
  payload: Record<string, any>;
  created_at: string;
}

export interface NewSession {
  title: string;
  // null for a chat with no project.
  project_path: string | null;
  agent: AgentKind;
  model: string | null;
  effort?: Effort | null;
  chain: ChainEntry[] | null;
  limit_policy: LimitPolicy | null;
  use_worktree: boolean;
  // null: the Settings default.
  access_level?: AccessLevel | null;
}

export interface GitInfo {
  is_repo: boolean;
  root: string | null;
  branch: string | null;
  has_commits: boolean;
  // Uncommitted changes in the user's checkout (`git status --short`).
  changes: string[];
}

export interface FolderEntry {
  name: string;
  path: string;
}

export interface FolderListing {
  // null at the top level (home folder and drives).
  path: string | null;
  parent: string | null;
  folders: FolderEntry[];
}

export class ApiError extends Error {
  constructor(
    readonly status: number,
    message: string,
    // The response's `detail` when it is an object, such as {message, changes} from removing a worktree.
    readonly detail: Record<string, any> | null = null,
  ) {
    super(message);
  }
}

async function request<T>(path: string, init?: RequestInit): Promise<T> {
  const response = await apiFetch(`/api${path}`, {
    ...init,
    headers: init?.body ? { "Content-Type": "application/json" } : undefined,
  });
  if (!response.ok) {
    const body = await response.json().catch(() => null);
    const detail = body?.detail && typeof body.detail === "object" && !Array.isArray(body.detail) ? body.detail : null;
    throw new ApiError(response.status, errorMessage(response, body), detail);
  }
  return response.status === 204 ? (undefined as T) : response.json();
}

function errorMessage(response: Response, body: any): string {
  const detail = body?.detail;
  if (typeof detail === "string") return detail;
  if (typeof detail?.message === "string") return detail.message;
  // FastAPI validation errors: [{loc: [..., "field"], msg: "..."}]
  if (Array.isArray(detail)) {
    return detail.map((d: any) => `${d.loc?.at(-1) ?? "input"}: ${d.msg}`).join("; ");
  }
  return `Request failed (${response.status})`;
}

// --- Skills (the hub library and each agent's `/` menu) ---

export type SkillSwitches = Record<AgentKind, boolean>;

export interface LibrarySkill {
  name: string;
  description: string;
  // "link": read where it lives on this PC; "copy": downloaded from a git repository or a zip.
  source: "link" | "copy";
  path: string;
  agents: SkillSwitches;
  // The CLI whose own folder a linked skill is in (that CLI already has it).
  origin: AgentKind | null;
  repo: string | null;
  commit: string | null;
  present: boolean;
  warnings: string[];
  scripts: string[];
}

export interface FoundSkill {
  name: string;
  description: string;
  path: string;
  // The skill's folder inside a download (repository or zip), sent back when adding it.
  subpath: string | null;
  content: string;
  scripts: string[];
  warnings: string[];
  suggested: SkillSwitches;
  exists: boolean;
}

export interface SkillPreview {
  staging_id: string | null;
  kind: "folder" | "zip" | "git";
  source: string;
  skills: FoundSkill[];
  problems: string[];
}

export interface ShareableSkill {
  name: string;
  description: string;
  path: string;
  agent: AgentKind;
  linked: boolean;
}

export interface SkillUpdateCheck {
  staging_id: string | null;
  commit: string | null;
  current_commit: string | null;
  up_to_date: boolean;
  skill_diff: string;
  added: string[];
  removed: string[];
  changed: string[];
}

export interface SlashCommand {
  name: string;
  description: string;
  // "skill": the agent's own; "library": from the hub library; "builtin": a CLI command; "hub": the hub's.
  kind: "skill" | "library" | "builtin" | "hub";
}

export interface CommandMenu {
  agent: AgentKind;
  commands: SlashCommand[];
  mcp_servers: { name: string; status: string }[];
  native_known: boolean;
}

/** A file an agent wrote to the session's outputs folder (backend/app/files/outputs.py). */
export interface OutputFile {
  // Relative to the outputs folder, with forward slashes.
  name: string;
  size: number;
  modified: number;
  path: string;
}

/** Whether Microsoft Office passed the hub's test conversion (backend/app/files/office.py). */
export interface OfficeStatus {
  status: "found" | "not found" | "checking";
  version: string | null;
  word: boolean;
  excel: boolean;
  error: string | null;
  checked_at: number | null;
}

export const api = {
  listSessions: () => request<AgentSession[]>("/sessions"),
  createSession: (body: NewSession) =>
    request<AgentSession>("/sessions", { method: "POST", body: JSON.stringify(body) }),
  deleteSession: (id: string) => request<void>(`/sessions/${id}`, { method: "DELETE" }),
  sendMessage: (id: string, text: string, attachments: string[] = []) =>
    request<AgentSession>(`/sessions/${id}/messages`, {
      method: "POST",
      body: JSON.stringify({ text, attachments }),
    }),
  // The raw file is the body, so it streams with no multipart encoding; answers once the text copy is made.
  uploadAttachment: async (id: string, file: File): Promise<Attachment> => {
    const response = await apiFetch(`/api/sessions/${id}/attachments?${new URLSearchParams({ name: file.name })}`, {
      method: "POST",
      headers: { "Content-Type": file.type || "application/octet-stream" },
      body: file,
    });
    if (!response.ok) {
      const body = await response.json().catch(() => null);
      throw new ApiError(response.status, errorMessage(response, body));
    }
    return response.json();
  },
  discardAttachment: (id: string, attachmentId: string) =>
    request<void>(`/sessions/${id}/attachments/${attachmentId}`, { method: "DELETE" }),
  // Opens the file with its own app on this PC (code and scripts are shown in Explorer instead).
  openAttachment: (id: string, attachmentId: string) =>
    request<{ action: "opened" | "revealed" }>(`/sessions/${id}/attachments/${attachmentId}/open`, { method: "POST" }),
  // Save as… for an attachment (a generated image's card): a copy at a full path the user chose.
  saveAttachment: (id: string, attachmentId: string, destination: string) =>
    request<{ path: string }>(`/sessions/${id}/attachments/${attachmentId}/save`, {
      method: "POST",
      body: JSON.stringify({ destination }),
    }),
  // A copy in the folder the session's agents work in, never replacing a file there (not for chats).
  saveAttachmentToProject: (id: string, attachmentId: string) =>
    request<{ path: string }>(`/sessions/${id}/attachments/${attachmentId}/save-to-project`, { method: "POST" }),
  listOutputs: (id: string) => request<OutputFile[]>(`/sessions/${id}/outputs`),
  // Opens an agent's file with its own app (scripts and code are shown in Explorer instead).
  openOutput: (id: string, name: string) =>
    request<{ action: "opened" | "revealed" }>(`/sessions/${id}/outputs/open`, {
      method: "POST",
      body: JSON.stringify({ name }),
    }),
  // Save as…: a copy at a full path the user chose.
  saveOutput: (id: string, name: string, destination: string) =>
    request<{ path: string }>(`/sessions/${id}/outputs/save`, {
      method: "POST",
      body: JSON.stringify({ name, destination }),
    }),
  // A web link from a previewed document, opened in the default browser by the backend (desktop app).
  openLink: (url: string) => request<void>("/links/open", { method: "POST", body: JSON.stringify({ url }) }),
  office: () => request<OfficeStatus>("/office"),
  // Runs the test conversion now; waits until it has finished (up to a minute).
  checkOffice: () => request<OfficeStatus>("/office/check", { method: "POST" }),
  // 409: no longer pending (answered, timed out or stopped); its approval_resolved event follows.
  answerApproval: (id: string, approvalId: string, decision: ApprovalDecision) =>
    request<AgentSession>(`/sessions/${id}/approvals/${approvalId}`, {
      method: "POST",
      body: JSON.stringify({ decision }),
    }),
  stop: (id: string) => request<AgentSession>(`/sessions/${id}/stop`, { method: "POST" }),
  updateSession: (id: string, body: SessionUpdate) =>
    request<AgentSession>(`/sessions/${id}`, { method: "PATCH", body: JSON.stringify(body) }),
  handoff: (id: string, body: HandoffRequest) =>
    request<AgentSession>(`/sessions/${id}/handoff`, { method: "POST", body: JSON.stringify(body) }),
  removeWorktree: (id: string, body: { commit?: boolean; discard?: boolean } = {}) =>
    request<AgentSession>(`/sessions/${id}/worktree/remove`, { method: "POST", body: JSON.stringify(body) }),
  getStint: (id: string, stintId: number) => request<StintDetail>(`/sessions/${id}/stints/${stintId}`),
  getSummary: (id: string) => request<SessionSummary>(`/sessions/${id}/summary`),
  // Waits until the agent has written it (up to a few minutes).
  writeSummary: (id: string) => request<AgentSummary>(`/sessions/${id}/summary`, { method: "POST" }),
  getUsage: () => request<Partial<Record<AgentKind, AgentUsage>>>("/usage"),
  localModels: () => request<LocalModels>("/local/models"),
  models: () => request<ModelCatalog>("/models"),
  // Sends a tiny prompt to each of the agent's models and waits (can take a few minutes).
  checkModels: (agent: CatalogAgent) =>
    request<ModelCatalog>("/models/check", { method: "POST", body: JSON.stringify({ agent }) }),
  getSettings: () => request<HubSettings>("/settings"),
  // Starts the agent's CLI for a moment (no model turn) and returns its MCP servers and tools.
  refreshMcpTools: (agent: McpAgent) =>
    request<McpToolList>(`/settings/mcp-tools/${agent}/refresh`, { method: "POST" }),
  putSettings: (body: HubSettings) => request<HubSettings>("/settings", { method: "PUT", body: JSON.stringify(body) }),
  streamUrl: (id: string) => `/api/sessions/${id}/stream`,
  listFolders: (path: string | null, showHidden = false) => {
    const params = new URLSearchParams();
    if (path) params.set("path", path);
    if (showHidden) params.set("show_hidden", "true");
    return request<FolderListing>(`/folders?${params}`);
  },
  gitInfo: (path: string) => request<GitInfo>(`/folders/git?${new URLSearchParams({ path })}`),
  skills: () => request<{ skills: LibrarySkill[]; root: string }>("/skills"),
  shareableSkills: () => request<{ skills: ShareableSkill[] }>("/skills/available"),
  previewSkills: (source: string) =>
    request<SkillPreview>("/skills/preview", { method: "POST", body: JSON.stringify({ source }) }),
  addSkills: (body: { source: string; staging_id: string | null; picks: { path: string; agents: SkillSwitches }[] }) =>
    request<{ added: string[]; skills: LibrarySkill[] }>("/skills", { method: "POST", body: JSON.stringify(body) }),
  setSkillAgents: (name: string, agents: Partial<SkillSwitches>) =>
    request<LibrarySkill>(`/skills/${encodeURIComponent(name)}`, { method: "PATCH", body: JSON.stringify({ agents }) }),
  removeSkill: (name: string) => request<void>(`/skills/${encodeURIComponent(name)}`, { method: "DELETE" }),
  checkSkillUpdate: (name: string) =>
    request<SkillUpdateCheck>(`/skills/${encodeURIComponent(name)}/update`, { method: "POST" }),
  applySkillUpdate: (name: string, staging_id: string) =>
    request<LibrarySkill>(`/skills/${encodeURIComponent(name)}/update/apply`, {
      method: "POST",
      body: JSON.stringify({ staging_id }),
    }),
  commands: (agent: AgentKind, where: { sessionId?: string; path?: string }, refresh = false) => {
    const params = new URLSearchParams({ agent });
    if (where.sessionId) params.set("session_id", where.sessionId);
    if (where.path) params.set("path", where.path);
    if (refresh) params.set("refresh", "true");
    return request<CommandMenu>(`/skills/commands?${params}`);
  },
};
