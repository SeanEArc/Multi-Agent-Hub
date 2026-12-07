import { useCallback, useEffect, useLayoutEffect, useRef, useState } from "react";
import {
  ACCESS_LEVELS,
  type AccessLevel,
  AGENT_NAMES,
  type AgentKind,
  type AgentSession,
  ApiError,
  accessName,
  api,
  type Effort,
  type HubSettings,
  type ProgressLayout,
  type SessionEvent,
  workdir,
} from "../../api";
import { AgentChip, agentClass } from "../../components/AgentBadge";
import { AccessPicker, AutoHandoffSwitch, FolderLock, ModelPicker } from "../../components/ComposerControls";
import { useLocalModels } from "../../components/ModelSelect";
import { StatusBadge } from "../../components/StatusBadge";
import { AttachFilesContext, sendWithFiles } from "../../lib/attachments";
import { deriveProgress, toolOutcomes } from "../../lib/progress";
import { HistoryView } from "../history/HistoryView";
import { PreviewPane } from "../preview/PreviewPane";
import { outputPreview, PreviewContext, type PreviewTarget } from "../preview/preview";
import { Composer } from "./Composer";
import { OutputFiles, OutputsProvider, useOutputList } from "./OutputFiles";
import { ProgressAside, ProgressCard } from "./ProgressPanel";
import { SwitchAgentDialog } from "./SwitchAgentDialog";
import { eventAnchor } from "./transcript/eventAnchor";
import { Transcript } from "./transcript/Transcript";
import { UsageMeters } from "./UsageMeters";
import { useSessionStream } from "./useSessionStream";
import { WorktreeDialog } from "./WorktreeDialog";

interface Props {
  session: AgentSession;
  onChanged: () => void;
  onDeleted: () => void;
  layout: ProgressLayout;
  onLayoutChange: (layout: ProgressLayout) => void;
  // Hub settings, for the auto handoff switch's default; null until loaded.
  settings: HubSettings | null;
}

export function SessionView({ session, onChanged, onDeleted, layout, onLayoutChange, settings }: Props) {
  const { events, status: liveStatus, connected } = useSessionStream(session.id);
  const status = liveStatus ?? session.status;
  const scroller = useRef<HTMLDivElement>(null);
  const stickToBottom = useRef(true);
  // The agent and model picked under the text box, waiting for the switch to be confirmed.
  const [switchTo, setSwitchTo] = useState<{ agent: AgentKind; model: string | null; effort: Effort | null } | null>(
    null,
  );
  const [savingPolicy, setSavingPolicy] = useState(false);
  const [controlError, setControlError] = useState<string | null>(null);
  const local = useLocalModels(session.agent === "ollama");
  const [showWorktree, setShowWorktree] = useState(false);
  const [view, setView] = useState<"transcript" | "history">("transcript");
  // A turn picked in the history, to scroll to once the transcript is back.
  const [jumpTo, setJumpTo] = useState<number | null>(null);
  // The file in the preview pane, if one is open.
  const [preview, setPreview] = useState<PreviewTarget | null>(null);
  // "Edit image" on any picture in the session adds it to the composer (which sets this).
  const attachRef = useRef<((files: File[]) => void) | null>(null);
  const attachFiles = useCallback((files: File[]) => attachRef.current?.(files), []);

  // Loaded again when the list may have changed: a turn ended or a tool finished.
  const outputs = useOutputList(session.id, `${status}:${lastOf(events, "tool_result", "completed")?.id ?? 0}`);

  // A file in the preview pane that an agent overwrote (new size or time) is shown again.
  useEffect(() => {
    const file = outputs.find((f) => f.name === preview?.outputName);
    if (!file) return;
    const next = outputPreview(session.id, file);
    if (next.version !== preview?.version) setPreview(next);
  }, [outputs, preview?.outputName]);

  // Keep the sidebar (and this session's current agent) in step when the live status changes.
  useEffect(() => {
    if (liveStatus && liveStatus !== session.status) onChanged();
  }, [liveStatus]);

  // A handoff starts a new stint; refresh so the header shows the new agent.
  const currentStintId = session.stints.at(-1)?.id;
  const latestStintId = events.at(-1)?.stint_id;
  useEffect(() => {
    if (latestStintId && currentStintId && latestStintId > currentStintId) onChanged();
  }, [latestStintId, currentStintId]);

  // Follow new events unless the user scrolled up to read, or show the turn picked in the history.
  useLayoutEffect(() => {
    const el = scroller.current;
    if (!el) return;
    if (jumpTo !== null) {
      const row = document.getElementById(eventAnchor(jumpTo));
      setJumpTo(null);
      if (row) {
        stickToBottom.current = false;
        // Centered, so the sticky progress card above the transcript doesn't cover it.
        row.scrollIntoView({ block: "center" });
        row.classList.add("jump-highlight");
        setTimeout(() => row.classList.remove("jump-highlight"), 2000);
        return;
      }
    }
    if (stickToBottom.current) el.scrollTop = el.scrollHeight;
  }, [events.length, status, view, jumpTo, outputs]);

  function showView(next: "transcript" | "history") {
    if (next === "transcript") stickToBottom.current = true;
    setView(next);
  }

  // The model belongs to the agent working now, not one before a handoff.
  const currentEvents = events.filter((e) => e.stint_id === currentStintId);
  const reported = lastOf(currentEvents, "started", "model");
  const reportedModel: string | undefined = reported?.payload.model ?? undefined;
  const lastUsageReport = lastOf(events, "rate_limit", "limit_reached");
  const agentName = AGENT_NAMES[session.agent];
  const model = reportedModel ?? session.reported_model ?? session.model ?? "default model";
  const busy = status === "working" || status === "handing_off" || status === "waiting_for_approval";
  const folder = workdir(session);
  // The panel layout has no side panel of its own, so one shows only when there are files to list.
  const filesAside = layout === "panel" && !preview && outputs.length > 0;
  const worktree = session.worktree;
  const outcomes = toolOutcomes(events);
  const progress = deriveProgress(events, outcomes, currentStintId, status === "working");
  const progressProps = { progress, outcomes, projectPath: folder, running: status === "working" };

  // The agent names its model once a turn starts (Codex after it ends); show it in the sidebar too.
  useEffect(() => {
    if (reportedModel && reportedModel !== session.reported_model) onChanged();
  }, [reportedModel, session.reported_model]);

  // The session's own choice, else the Settings default; the hub reads it when a limit happens.
  const autoHandoff = (session.limit_policy ?? settings?.limit_policy) === "auto";

  async function changeAutoHandoff(on: boolean) {
    setSavingPolicy(true);
    setControlError(null);
    try {
      await api.updateSession(session.id, { limit_policy: on ? "auto" : "ask" });
      onChanged();
    } catch (err) {
      setControlError(err instanceof Error ? err.message : String(err));
    } finally {
      setSavingPolicy(false);
    }
  }

  async function changeEffort(effort: Effort | null) {
    setControlError(null);
    try {
      await api.updateSession(session.id, { effort });
      onChanged();
    } catch (err) {
      setControlError(err instanceof Error ? err.message : String(err));
    }
  }

  async function changeAccess(access_level: AccessLevel | null) {
    setControlError(null);
    try {
      await api.updateSession(session.id, { access_level });
      onChanged();
    } catch (err) {
      setControlError(err instanceof Error ? err.message : String(err));
    }
  }

  // The level the current agent actually got (the local model always Project); older backends don't send it.
  const access = session.effective_access_level;
  const localAgent = session.agent === "ollama";

  async function remove() {
    const files = session.chat
      ? "Its chat folder and any files the agent made there are deleted too."
      : worktree?.status === "active"
        ? `Its worktree folder is removed too; the branch ${worktree.branch} is kept.`
        : "Files in the project folder are not touched.";
    if (!confirm(`Delete "${session.title}" and its history? ${files}`)) return;
    try {
      await api.deleteSession(session.id);
    } catch (err) {
      if (err instanceof ApiError && err.detail?.changes) {
        alert(
          "The worktree has uncommitted changes. Open Worktree to commit or discard them, then delete the session.",
        );
        return;
      }
      throw err;
    }
    onDeleted();
  }

  return (
    // The current agent's color (--agent) tints the composer, the spinner and the prompt marks.
    <section className={`session-view ${agentClass(session.agent)}`}>
      <header className="session-header">
        <div className="session-heading">
          <h1>{session.title}</h1>
          <div className="session-meta">
            <AgentChip agent={session.agent} />
            <span className="chip">{model}</span>
            {access && (
              <span
                className={`chip access-${access}`}
                title={`Access: ${ACCESS_LEVELS.find((l) => l.level === access)?.description}${localAgent ? " The local model always works at Project." : ""}`}
              >
                {access === "full" ? "⚠" : "🛡"} {accessName(access)}
              </span>
            )}
            {worktree && (
              <button
                type="button"
                className={`chip chip-button${worktree.status === "removed" ? " removed" : ""}`}
                onClick={() => setShowWorktree(true)}
                title={
                  worktree.status === "active" ? "Worktree branch" : "The worktree was removed; the branch is kept"
                }
              >
                ⑂ {worktree.branch}
              </button>
            )}
            <span className="path" title={folder}>
              {session.chat ? "Chat, no project folder" : session.project_path}
            </span>
          </div>
          {session.agent === "ollama" && (
            <div className="hint">
              Runs on this PC with no subscription. Local models are slower and weaker at coding than Claude and Codex:
              check their changes, and hand off if one gets stuck.
            </div>
          )}
        </div>
        <div className="session-actions">
          <UsageMeters refreshKey={lastUsageReport?.id} current={session.agent} />
          {!connected && <span className="muted small">Reconnecting…</span>}
          <StatusBadge status={status} />
          <div className="layout-switch" role="group" aria-label="View">
            {(["transcript", "history"] as const).map((option) => (
              <button
                type="button"
                key={option}
                aria-pressed={view === option}
                onClick={() => showView(option)}
                title={option === "transcript" ? "The conversation" : "A summary, then each agent's turns and handoffs"}
              >
                {option === "transcript" ? "Transcript" : "History"}
              </button>
            ))}
          </div>
          <div className="layout-switch" role="group" aria-label="Progress layout">
            {(["panel", "split"] as const).map((option) => (
              <button
                type="button"
                key={option}
                aria-pressed={layout === option}
                onClick={() => onLayoutChange(option)}
                title={
                  option === "panel"
                    ? "Plan and subagents above the transcript"
                    : "Plan, subagents and files in a side panel"
                }
              >
                {option === "panel" ? "Panel" : "Split"}
              </button>
            ))}
          </div>
          <button type="button" className="button subtle" onClick={() => void remove()} title="Delete session">
            Delete
          </button>
        </div>
      </header>

      <PreviewContext.Provider value={{ current: preview, show: setPreview }}>
        <AttachFilesContext.Provider value={attachFiles}>
          <OutputsProvider sessionId={session.id} files={outputs}>
            <div className={`session-body ${layout}${preview ? " previewing" : ""}${filesAside ? " with-files" : ""}`}>
              <div className="session-main">
                {view === "history" ? (
                  // Its own element, so it opens at the top rather than at the transcript's scroll position.
                  <div key="history" className="transcript-scroller">
                    <HistoryView
                      session={session}
                      events={events}
                      status={status}
                      projectPath={folder}
                      onShowInTranscript={(eventId) => {
                        setView("transcript");
                        setJumpTo(eventId);
                      }}
                      onChanged={onChanged}
                    />
                  </div>
                ) : (
                  <div
                    className="transcript-scroller"
                    ref={scroller}
                    // Pictures in the conversation load after their rows; stay at the bottom as they do.
                    onLoadCapture={(e) => {
                      if (stickToBottom.current) e.currentTarget.scrollTop = e.currentTarget.scrollHeight;
                    }}
                    onScroll={(e) => {
                      const el = e.currentTarget;
                      stickToBottom.current = el.scrollHeight - el.scrollTop - el.clientHeight < 80;
                    }}
                  >
                    {events.length === 0 && status === "ready" ? (
                      <div className="empty-state">
                        <p>Send a message to start {agentName} in</p>
                        <code>{folder}</code>
                      </div>
                    ) : (
                      <Transcript
                        sessionId={session.id}
                        events={events}
                        status={status}
                        projectPath={folder}
                        chat={session.chat}
                        onAcceptHandoff={async (agent, model, effort) => {
                          stickToBottom.current = true;
                          await api.handoff(session.id, { agent, model, effort });
                          onChanged();
                        }}
                        // In the split layout the card stands in for the side panel on narrow windows.
                        header={<ProgressCard {...progressProps} />}
                      />
                    )}
                  </div>
                )}

                <Composer
                  status={status}
                  agent={session.agent}
                  loadCommands={async () => (await api.commands(session.agent, { sessionId: session.id })).commands}
                  commandsKey={`${session.id}:${session.agent}`}
                  attachRef={attachRef}
                  notes={controlError ? <span className="hint warning">{controlError}</span> : undefined}
                  picker={
                    <ModelPicker
                      agent={session.agent}
                      model={session.model}
                      effort={session.effort ?? null}
                      local={local}
                      disabled={busy}
                      title={
                        busy
                          ? "Stop the running turn to switch"
                          : `Messages go to ${agentName} (${model}). Pick another agent or model to switch.`
                      }
                      onChange={(agent, model, effort) => {
                        if (agent !== session.agent || model !== session.model) setSwitchTo({ agent, model, effort });
                        else if (effort !== (session.effort ?? null)) void changeEffort(effort);
                      }}
                    />
                  }
                  controls={
                    <>
                      <FolderLock chat={session.chat} path={session.project_path} />
                      {access && (
                        <AccessPicker
                          level={localAgent ? access : (session.access_level ?? null)}
                          // The default now (from Settings; older backends: while the session follows it, the level it got).
                          defaultLevel={
                            localAgent
                              ? null
                              : (settings?.resolved_access_level ?? (session.access_level ? null : access))
                          }
                          disabled={localAgent}
                          title={
                            localAgent
                              ? "The local model always works at Project: its tools stay in the folder."
                              : undefined
                          }
                          hint={
                            busy
                              ? "Applies from the agent's next turn; the running turn keeps its level."
                              : "Applies from the agent's next turn."
                          }
                          onChange={(level) => void changeAccess(level)}
                        />
                      )}
                      {settings?.chaining_enabled !== false && settings && (
                        <AutoHandoffSwitch
                          checked={autoHandoff}
                          disabled={savingPolicy}
                          onChange={(on) => void changeAutoHandoff(on)}
                        />
                      )}
                    </>
                  }
                  onSend={async (text, files) => {
                    showView("transcript");
                    await sendWithFiles(session.id, text, files);
                    onChanged();
                  }}
                  onStop={async () => {
                    await api.stop(session.id);
                    onChanged();
                  }}
                />
              </div>
              {layout === "split" && !preview && (
                <ProgressAside {...progressProps}>
                  <OutputFiles />
                </ProgressAside>
              )}
              {filesAside && (
                <aside className="progress-aside" aria-label="Files from agents">
                  <OutputFiles />
                </aside>
              )}
              {preview && <PreviewPane target={preview} onClose={() => setPreview(null)} />}
            </div>
          </OutputsProvider>
        </AttachFilesContext.Provider>
      </PreviewContext.Provider>

      {showWorktree && worktree && (
        <WorktreeDialog
          session={session}
          worktree={worktree}
          busy={busy}
          onDone={onChanged}
          onClose={() => setShowWorktree(false)}
        />
      )}

      {switchTo && (
        <SwitchAgentDialog
          session={session}
          agent={switchTo.agent}
          model={switchTo.model}
          effort={switchTo.effort}
          onDone={() => {
            stickToBottom.current = true;
            onChanged();
          }}
          onClose={() => setSwitchTo(null)}
        />
      )}
    </section>
  );
}

function lastOf(events: SessionEvent[], ...types: string[]): SessionEvent | undefined {
  for (let i = events.length - 1; i >= 0; i--) if (types.includes(events[i].type)) return events[i];
  return undefined;
}
