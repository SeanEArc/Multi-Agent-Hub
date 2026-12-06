// Sessions, their stints, events and summaries (see backend/app/api/sessions.py).
import type { PlanItem } from "../lib/progress";
import { type AccessLevel, type AgentKind, type Effort, SHORT_NAMES } from "./agents";
import { request } from "./client";

export type SessionStatus =
  | "ready"
  | "working"
  | "handing_off"
  | "waiting_for_input"
  | "waiting_for_approval"
  | "completed"
  | "failed";

/** "Claude (opus)" or "Codex (gpt-6.1-sol)": the current agent and the model it uses. */
export function agentLabel(session: AgentSession): string {
  return `${SHORT_NAMES[session.agent]} (${sessionModel(session)})`;
}

/** The model the session's agent runs: the one it reported, the one asked for, or "default". */
export function sessionModel(session: AgentSession): string {
  return session.reported_model ?? session.model ?? "default";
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

export const sessionsApi = {
  listSessions: () => request<AgentSession[]>("/sessions"),
  createSession: (body: NewSession) =>
    request<AgentSession>("/sessions", { method: "POST", body: JSON.stringify(body) }),
  deleteSession: (id: string) => request<void>(`/sessions/${id}`, { method: "DELETE" }),
  sendMessage: (id: string, text: string, attachments: string[] = []) =>
    request<AgentSession>(`/sessions/${id}/messages`, {
      method: "POST",
      body: JSON.stringify({ text, attachments }),
    }),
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
  streamUrl: (id: string) => `/api/sessions/${id}/stream`,
};
