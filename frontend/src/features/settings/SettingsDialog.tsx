import { type FormEvent, useEffect, useRef, useState } from "react";
import {
  ACCESS_LEVELS,
  type AccessLevel,
  type AgentKind,
  api,
  type CatalogAgent,
  type Effort,
  effortName,
  effortsFor,
  type HubSettings,
  type McpAgent,
  type McpAllowList,
  type McpServer,
  type McpToolList,
  type ModelCatalog,
  type OfficeStatus,
  type ProgressLayout,
} from "../../api";
import { AGENT_OPTIONS, FULL_ACCESS_WARNING } from "../../components/ComposerControls";
import { firstModel, localProblem, ModelSelect, useLocalModels, useModelCatalog } from "../../components/ModelSelect";
import { useTheme } from "../../lib/theme";
import { ChainEditor } from "./ChainEditor";

interface Props {
  onClose: () => void;
}

/** Defaults for new sessions, chaining and handoff, and how sessions are shown. */
export function SettingsDialog({ onClose }: Props) {
  const dialog = useRef<HTMLDialogElement>(null);
  const [settings, setSettings] = useState<HubSettings | null>(null);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [theme, setTheme] = useTheme();
  const local = useLocalModels(true);
  const { catalog } = useModelCatalog();
  // Older backends don't send it: chaining was always on.
  const chaining = settings?.chaining_enabled ?? true;
  const defaultAgent = settings?.default_agent ?? "claude";
  // A named model is always chosen; one saved before this (or never set) shows the agent's first model.
  const defaultModel = settings?.default_model ?? firstModel(defaultAgent, local, catalog);

  useEffect(() => {
    dialog.current?.showModal();
    api.getSettings().then(setSettings, (e) => setError(e instanceof Error ? e.message : String(e)));
  }, []);

  async function submit(e: FormEvent) {
    e.preventDefault();
    if (!settings) return;
    setBusy(true);
    setError(null);
    try {
      await api.putSettings({ ...settings, default_model: defaultModel });
      dialog.current?.close();
    } catch (err) {
      setError(err instanceof Error ? err.message : String(err));
      setBusy(false);
    }
  }

  return (
    <dialog ref={dialog} className="dialog" onClose={onClose}>
      <form onSubmit={submit}>
        <h2>Settings</h2>
        <div className="field">
          <span>Theme</span>
          <div className="layout-switch" role="group" aria-label="Theme">
            {(["system", "light", "dark"] as const).map((option) => (
              <button key={option} type="button" aria-pressed={theme === option} onClick={() => setTheme(option)}>
                {option === "system" ? "System" : option === "light" ? "Light" : "Dark"}
              </button>
            ))}
          </div>
          <span className="hint">
            System follows the Windows light or dark setting. Applies right away, in this browser.
          </span>
        </div>
        {settings ? (
          <>
            <div className="field">
              <span>New sessions start with</span>
              <div className="field-row">
                <select
                  aria-label="Default agent"
                  value={defaultAgent}
                  onChange={(e) => {
                    const agent = e.target.value as AgentKind;
                    setSettings({
                      ...settings,
                      default_agent: agent,
                      default_model: firstModel(agent, local, catalog),
                    });
                  }}
                >
                  {AGENT_OPTIONS.map((o) => (
                    <option key={o.agent} value={o.agent}>
                      {o.label}
                    </option>
                  ))}
                </select>
                <ModelSelect
                  aria-label="Default model"
                  agent={defaultAgent}
                  value={defaultModel}
                  local={local}
                  noDefault
                  onChange={(default_model) => setSettings({ ...settings, default_model })}
                />
                {defaultAgent !== "ollama" && (
                  <select
                    aria-label="Default effort"
                    title="Reasoning effort"
                    value={defaultEffortShown(defaultAgent, settings.default_effort)}
                    onChange={(e) => setSettings({ ...settings, default_effort: e.target.value as Effort })}
                  >
                    {effortsFor(defaultAgent).map((effort) => (
                      <option key={effort} value={effort}>
                        {effortName(defaultAgent, effort)} effort
                      </option>
                    ))}
                  </select>
                )}
              </div>
              <span className={`hint${settings.default_agent === "ollama" && localProblem(local) ? " warning" : ""}`}>
                {settings.default_agent === "ollama" && localProblem(local)
                  ? localProblem(local)
                  : "The agent, model and reasoning effort a new session starts with (Claude and Codex also use this effort when they take over in a handoff). You can change them in the box by Send."}
              </span>
            </div>
            <ModelCheck />
            <label>
              Default access level
              <select
                value={settings.default_access_level ?? ""}
                onChange={(e) =>
                  setSettings({ ...settings, default_access_level: (e.target.value || null) as AccessLevel | null })
                }
              >
                <option value="">App default (HUB_ACCESS_LEVEL, Ask unless set)</option>
                {ACCESS_LEVELS.map((l) => (
                  <option key={l.level} value={l.level}>
                    {l.name}: {l.description.replace(/\.$/, "").toLowerCase()}
                  </option>
                ))}
              </select>
              <span className={`hint${settings.default_access_level === "full" ? " warning" : ""}`}>
                {settings.default_access_level === "full"
                  ? FULL_ACCESS_WARNING
                  : "What agents may do without asking in sessions that don't pick a level, existing ones included, from their next turn. The local model always works at Project."}
              </span>
            </label>
            <McpTools
              allowed={settings.mcp_allowed_tools ?? { claude: [], codex: [] }}
              lists={settings.mcp_tools ?? {}}
              onChange={(mcp_allowed_tools) => setSettings({ ...settings, mcp_allowed_tools })}
            />

            <div className="field">
              <label className="checkbox">
                <input
                  type="checkbox"
                  role="switch"
                  checked={chaining}
                  onChange={(e) => setSettings({ ...settings, chaining_enabled: e.target.checked })}
                />
                Allow chaining
              </label>
              {!chaining && (
                <span className="hint">
                  A usage limit stops the session and waits for you; no other agent takes over. You can still switch
                  agents yourself under the text box.
                </span>
              )}
            </div>
            {chaining && (
              <>
                <div className="field">
                  <span>Default handoff chain</span>
                  <ChainEditor
                    chain={settings.default_chain}
                    onChange={(default_chain) => setSettings({ ...settings, default_chain })}
                  />
                  <span className="hint">
                    When an agent hits its usage limit, the next agent below it takes over from a brief of the task and
                    the git diff.
                  </span>
                </div>
                <div className="field">
                  <label className="checkbox">
                    <input
                      type="checkbox"
                      role="switch"
                      checked={settings.limit_policy === "auto"}
                      onChange={(e) => setSettings({ ...settings, limit_policy: e.target.checked ? "auto" : "ask" })}
                    />
                    Auto handoff by default
                  </label>
                  <span className="hint">
                    {settings.limit_policy === "auto"
                      ? "New sessions start with Auto handoff on: the next agent takes over at once when usage runs out."
                      : "New sessions start with Auto handoff off: the hub offers the next agent and waits for you."}{" "}
                    Each session can change it under the text box.
                  </span>
                </div>
              </>
            )}
            <label>
              Default local model
              <ModelSelect
                agent="ollama"
                value={settings.local_model}
                local={local && { ...local, default: local.default && !settings.local_model ? local.default : null }}
                onChange={(local_model) => setSettings({ ...settings, local_model })}
              />
              <span className="hint">
                {local && !local.available
                  ? local.error
                  : "Used by local sessions, chain entries and handoffs that don't pick a model. Default: the first installed model that can use tools."}
              </span>
            </label>
            <label>
              Show a session's plan and subagents
              <select
                value={settings.progress_layout}
                onChange={(e) => setSettings({ ...settings, progress_layout: e.target.value as ProgressLayout })}
              >
                <option value="panel">In a panel above the transcript</option>
                <option value="split">In a side panel, with the files changed</option>
              </select>
            </label>
          </>
        ) : (
          !error && <p className="muted">Loading…</p>
        )}
        <OfficeLine />

        {error && <div className="composer-error">{error}</div>}

        <div className="dialog-actions">
          <button type="button" className="button" onClick={() => dialog.current?.close()}>
            Cancel
          </button>
          <button type="submit" className="button primary" disabled={busy || !settings}>
            Save
          </button>
        </div>
      </form>
    </dialog>
  );
}

const CHECK_AGENTS: { agent: CatalogAgent; label: string }[] = [
  { agent: "claude", label: "Claude Code" },
  { agent: "codex", label: "Codex" },
];

/** "11 available, 2 not on your plan, 1 not checked yet". */
/** The default effort as the picker shows it: Codex stops at Extra high, as the backend does when it starts one. */
function defaultEffortShown(agent: AgentKind, effort: Effort | null | undefined): Effort {
  const value = effort ?? "medium";
  return effortsFor(agent).includes(value) ? value : "xhigh";
}

function checkSummary(catalog: ModelCatalog, agent: CatalogAgent): string {
  const models = catalog[agent] ?? [];
  const yes = models.filter((m) => m.available === true).length;
  const no = models.filter((m) => m.available === false).length;
  const unknown = models.length - yes - no;
  const parts = [`${yes} available`];
  if (no) parts.push(`${no} not on your plan`);
  if (unknown) parts.push(`${unknown} not checked yet`);
  return parts.join(", ");
}

function formatTime(iso: string | null | undefined): string | null {
  if (!iso) return null;
  const date = new Date(iso);
  return Number.isNaN(date.getTime()) ? null : date.toLocaleString();
}

/** "Microsoft Office: found / not found", from the hub's test conversion, with a button to check again. */
function OfficeLine() {
  const [office, setOffice] = useState<OfficeStatus | null>(null);
  const [checking, setChecking] = useState(false);
  const [error, setError] = useState<string | null>(null);

  useEffect(() => {
    let current = true;
    let timer: number | undefined;
    // The startup check runs in the background: look again until it has an answer.
    const load = () =>
      api.office().then(
        (status) => {
          if (!current) return;
          setOffice(status);
          if (status.status === "checking") timer = window.setTimeout(load, 2000);
        },
        (e) => current && setError(e instanceof Error ? e.message : String(e)),
      );
    void load();
    return () => {
      current = false;
      window.clearTimeout(timer);
    };
  }, []);

  async function recheck() {
    setChecking(true);
    setError(null);
    try {
      setOffice(await api.checkOffice());
    } catch (err) {
      setError(err instanceof Error ? err.message : String(err));
    } finally {
      setChecking(false);
    }
  }

  const busy = checking || office?.status === "checking";
  const shown = !office
    ? "…"
    : office.status === "found"
      ? `found${office.version ? ` (version ${office.version})` : ""}`
      : office.status;
  return (
    <div className="field">
      <span>Microsoft Office</span>
      <div className="model-check-row office-row">
        <span className={`office-status office-${office?.status.replace(" ", "-") ?? "loading"}`}>
          {busy ? "checking…" : shown}
        </span>
        <button type="button" className="button" disabled={busy} onClick={() => void recheck()}>
          Check again
        </button>
      </div>
      <span className={`hint${error ? " warning" : ""}`}>
        {error
          ? error
          : office?.status === "found"
            ? "Agents can have Word save page images of a document and show their edits as tracked changes."
            : office?.status === "not found"
              ? `${office.error ? `${office.error} ` : ""}Agents still read, check and edit Word and Excel files without Office.`
              : "The hub opens a tiny document in hidden Word to see whether Office works (alerts off, read-only)."}
      </span>
    </div>
  );
}

/** Buttons that try each of an agent's models once, so the pickers know which the plan can use. */
function ModelCheck() {
  const { catalog, offline, setCatalog } = useModelCatalog();
  const [running, setRunning] = useState<Partial<Record<CatalogAgent, boolean>>>({});
  const [errors, setErrors] = useState<Partial<Record<CatalogAgent, string | null>>>({});

  async function check(agent: CatalogAgent) {
    setRunning((r) => ({ ...r, [agent]: true }));
    setErrors((e) => ({ ...e, [agent]: null }));
    try {
      setCatalog(await api.checkModels(agent));
    } catch (err) {
      setErrors((e) => ({ ...e, [agent]: err instanceof Error ? err.message : String(err) }));
    } finally {
      setRunning((r) => ({ ...r, [agent]: false }));
    }
  }

  return (
    <div className="field">
      <span>Check which models my plan can use</span>
      <ul className="model-check">
        {CHECK_AGENTS.map(({ agent, label }) => {
          const checked = formatTime(catalog?.checked_at?.[agent]);
          return (
            <li key={agent} className="model-check-row">
              <button
                type="button"
                className="button"
                disabled={!!running[agent] || offline || !catalog}
                onClick={() => void check(agent)}
              >
                {label}
              </button>
              <span className={`hint${errors[agent] ? " warning" : ""}`}>
                {running[agent]
                  ? "Checking… this uses a little of your usage and can take a minute or two."
                  : errors[agent]
                    ? errors[agent]
                    : catalog && !offline
                      ? `${checkSummary(catalog, agent)}${checked ? `. Last checked ${checked}` : ". Not checked yet"}`
                      : offline
                        ? "The model list couldn't be loaded; showing a built-in list."
                        : "Loading…"}
              </span>
            </li>
          );
        })}
      </ul>
      <span className="hint">
        Sends a tiny prompt to each model once. The list also updates by itself as you use models: one your plan can't
        use is marked "not on your plan".{" "}
        {catalog && !offline
          ? catalog.codex_source === "account"
            ? "Codex models come from your Codex account."
            : "Codex's account list wasn't found; showing a built-in list."
          : ""}
      </span>
    </div>
  );
}

function count(n: number, noun: string): string {
  return `${n} ${noun}${n === 1 ? "" : "s"}`;
}

// A server none of whose tools can be allowed for one shared reason (Codex's built-in servers: the backend's
// `CODEX_BUILT_IN`) is listed collapsed, with the reason shown once instead of on every tool.
function sharedReason(server: McpServer): string | null {
  const first = server.tools[0]?.reason;
  return first && server.tools.every((t) => !t.allowable && t.reason === first) ? first : null;
}
// The backend refuses more (`MCP_ALLOW_LIMIT` in app/models/mcp.py).
const MCP_ALLOW_LIMIT = 100;
const MCP_AGENTS: { agent: McpAgent; label: string }[] = [
  { agent: "claude", label: "Claude Code" },
  { agent: "codex", label: "Codex" },
];

/** Revision 7 PR 3: the MCP tools each agent may run without asking, picked from the list its CLI last reported. */
function McpTools({
  allowed,
  lists,
  onChange,
}: {
  allowed: McpAllowList;
  lists: Partial<Record<McpAgent, McpToolList | null>>;
  onChange: (allowed: McpAllowList) => void;
}) {
  const [fresh, setFresh] = useState<Partial<Record<McpAgent, McpToolList>>>({});
  const [running, setRunning] = useState<Partial<Record<McpAgent, boolean>>>({});
  const [errors, setErrors] = useState<Partial<Record<McpAgent, string | null>>>({});

  async function refresh(agent: McpAgent) {
    setRunning((r) => ({ ...r, [agent]: true }));
    setErrors((e) => ({ ...e, [agent]: null }));
    try {
      const list = await api.refreshMcpTools(agent);
      setFresh((f) => ({ ...f, [agent]: list }));
    } catch (err) {
      setErrors((e) => ({ ...e, [agent]: err instanceof Error ? err.message : String(err) }));
    } finally {
      setRunning((r) => ({ ...r, [agent]: false }));
    }
  }

  function toggle(agent: McpAgent, server: string, tool: string, on: boolean) {
    const rest = allowed[agent].filter((e) => !(e.server === server && e.tool === tool));
    if (on && rest.length >= MCP_ALLOW_LIMIT) {
      setErrors((e) => ({
        ...e,
        [agent]: `At most ${MCP_ALLOW_LIMIT} MCP tools can be allowed per agent; untick some first.`,
      }));
      return;
    }
    onChange({ ...allowed, [agent]: on ? [...rest, { server, tool }] : rest });
  }

  return (
    <div className="field">
      <span>MCP tools agents may use without asking</span>
      <span className="hint warning">
        An allowed tool runs without an approval card at Project, Ask and Auto, so it can spend that service&apos;s
        credit or act on it (send, change, delete, buy) without asking you. Allow only tools you trust. Others ask or
        are refused as the access level says.
      </span>
      <span className="hint">
        Refresh lists the servers set up for your user account; a project&apos;s own servers appear after a turn in that
        project. At most {MCP_ALLOW_LIMIT} tools per agent.
      </span>
      {MCP_AGENTS.map(({ agent, label }) => {
        const list = fresh[agent] ?? lists[agent] ?? null;
        const isAllowed = (server: string, tool: string) =>
          allowed[agent].some((e) => e.server === server && e.tool === tool);
        const listed = new Set(list?.servers.flatMap((s) => s.tools.map((t) => `${s.name}\u0000${t.name}`)) ?? []);
        const unlisted = allowed[agent].filter((e) => !listed.has(`${e.server}\u0000${e.tool}`));
        return (
          <div key={agent} className="mcp-agent">
            <div className="model-check-row">
              <button type="button" className="button" disabled={!!running[agent]} onClick={() => void refresh(agent)}>
                Refresh {label}
              </button>
              <span className={`hint${errors[agent] ? " warning" : ""}`}>
                {running[agent]
                  ? `Asking ${label} for its MCP servers (no prompt is sent)…`
                  : errors[agent]
                    ? errors[agent]
                    : list
                      ? `${count(list.servers.length, "server")}, ${count(allowed[agent].length, "tool")} allowed`
                      : `No list yet: Refresh asks ${label} for its MCP servers.`}
              </span>
            </div>
            {list?.servers.map((server) => (
              <McpServerTools
                key={server.name}
                server={server}
                isAllowed={isAllowed}
                onToggle={(s, t, on) => toggle(agent, s, t, on)}
              />
            ))}
            {unlisted.length > 0 && (
              <ul className="mcp-tools">
                {unlisted.map((e) => (
                  <li key={`${e.server}/${e.tool}`}>
                    <label className="checkbox">
                      <input type="checkbox" checked onChange={() => toggle(agent, e.server, e.tool, false)} />
                      {e.server} · {e.tool} <span className="muted">(not in the last list)</span>
                    </label>
                  </li>
                ))}
              </ul>
            )}
          </div>
        );
      })}
    </div>
  );
}

function McpServerTools({
  server,
  isAllowed,
  onToggle,
}: {
  server: McpServer;
  isAllowed: (server: string, tool: string) => boolean;
  onToggle: (server: string, tool: string, on: boolean) => void;
}) {
  const allowedCount = server.tools.filter((t) => isAllowed(server.name, t.name)).length;
  const blocked = sharedReason(server);
  return (
    <details className="mcp-server" open={!blocked && server.tools.length <= 20}>
      <summary>
        {server.name}{" "}
        <span className="muted">
          · {server.status ?? "unknown"} · {count(server.tools.length, "tool")}
          {allowedCount ? `, ${allowedCount} allowed` : ""}
        </span>
      </summary>
      {blocked && <span className="hint">{blocked}</span>}
      {server.tools.length ? (
        <ul className="mcp-tools">
          {server.tools.map((tool) => {
            const reason = tool.allowable ? null : (tool.reason ?? "Can't be allowed.");
            return (
              <li key={tool.name} title={reason ?? undefined}>
                <label className="checkbox">
                  <input
                    type="checkbox"
                    disabled={!!reason}
                    checked={!reason && isAllowed(server.name, tool.name)}
                    onChange={(e) => onToggle(server.name, tool.name, e.target.checked)}
                  />
                  {tool.name}
                </label>
                {reason && !blocked && <span className="hint">Can&apos;t be allowed: {reason}</span>}
              </li>
            );
          })}
        </ul>
      ) : (
        <span className="hint">No tools listed (the server isn&apos;t connected).</span>
      )}
    </details>
  );
}
