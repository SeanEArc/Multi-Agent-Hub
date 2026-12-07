// The agents, their reasoning efforts and access levels.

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

// Agents the backend can run. The local model also needs Ollama running (see api.localModels).
export const AVAILABLE_AGENTS: AgentKind[] = ["claude", "codex", "ollama"];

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
