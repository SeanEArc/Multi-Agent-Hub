import { Fragment, type ReactNode } from "react";
import type { AgentKind, Effort, SessionEvent, SessionStatus } from "../../../api";
import { AgentName, agentClass } from "../../../components/AgentBadge";
import { MarkdownText } from "../../../components/MarkdownText";
import { messageAttachments } from "../../../lib/attachments";
import { agentName } from "../../../lib/format";
import { editedPaths, isSubagent, stepsByParent, toolOutcomes } from "../../../lib/progress";
import { formatTokens, NO_TOKENS, turnTokens } from "../../history/history";
import { MessageAttachments } from "../Attachments";
import { ChatOutputs, useOutputs } from "../OutputFiles";
import { outputChanges } from "../outputs";
import { ApprovalCard, inlineCode, ReviewerLine } from "./ApprovalCard";
import { CompactedRow } from "./CompactedRow";
import { eventAnchor } from "./eventAnchor";
import { GeneratedImage } from "./GeneratedImage";
import { HandoffDivider } from "./HandoffDivider";
import { HandoffOffer } from "./HandoffOffer";
import { PlanRow } from "./PlanList";
import { SubagentSteps } from "./SubagentSteps";
import { ToolRow } from "./ToolRow";
import { TurnEnd, UsageSummary } from "./TurnEnd";

interface Props {
  sessionId: string;
  events: SessionEvent[];
  status: SessionStatus;
  projectPath: string;
  // A chat has no project folder (a generated image's card then has no Save to project).
  chat?: boolean;
  // Confirms a handoff the hub offered after a usage limit (the "ask first" policy).
  onAcceptHandoff: (agent: AgentKind, model: string | null, effort: Effort | null) => Promise<void>;
  // Shown at the top of the transcript (the progress card).
  header?: ReactNode;
}

// A generated image (Codex's `imageGeneration` item), shown as a picture card rather than a tool row.
const GENERATE_IMAGE = "GenerateImage";

// Events that end a turn. The plan as it stood then is shown in the transcript.
const TURN_ENDS = ["completed", "question", "error", "limit_reached", "user_message", "handoff"];

/**
 * Renders a session's events as a conversation, pairing each tool call with its result.
 * A subagent's steps are folded under the tool call that started it.
 */
export function Transcript({ sessionId, events, status, projectPath, chat = false, onAcceptHandoff, header }: Props) {
  const outcomes = toolOutcomes(events);
  const { results, denied } = outcomes;
  const steps = stepsByParent(events);
  const running = status === "working";
  // Approval cards are matched with their answers by id; a card after the last turn end may still be waiting.
  const resolutions = new Map<string, Record<string, any>>();
  let lastTurnEnd = -1;
  events.forEach((event, index) => {
    if (event.type === "approval_resolved" && event.payload.by !== "reviewer")
      resolutions.set(event.payload.approval_id, event.payload);
    if (TURN_ENDS.includes(event.type)) lastTurnEnd = index;
  });
  const turnOpen = status === "waiting_for_approval" || status === "working";

  // Each turn's plan is shown once, as it stood when the turn ended; the running turn's is in the progress panel.
  const finalPlans = new Set<number>();
  let latestPlan: SessionEvent | null = null;
  for (const event of events) {
    if (event.type === "plan") latestPlan = event;
    else if (latestPlan && TURN_ENDS.includes(event.type)) {
      finalPlans.add(latestPlan.id);
      latestPlan = null;
    }
  }

  const tokens = turnTokens(events);
  let lastUsage: SessionEvent | null = null;
  let lastTokens = NO_TOKENS;
  // Files the current turn edited, for its turn-end row.
  let turnFiles = new Set<string>();
  // Files agents wrote for the user, shown after the tool call that wrote them.
  const written = outputChanges(events, useOutputs()?.files ?? [], running);
  const renderEvent = (event: SessionEvent, index: number) => {
    const p = event.payload;
    if (event.type === "tool_use") for (const path of editedPaths(p.name, p.input ?? {})) turnFiles.add(path);
    if (p.parent_tool_use_id) return null;
    const files = turnFiles.size;
    if (TURN_ENDS.includes(event.type)) turnFiles = new Set();
    switch (event.type) {
      case "handoff":
        lastUsage = null;
        return (
          <HandoffDivider
            key={event.id}
            sessionId={sessionId}
            event={event}
            // A switch that waited stops waiting once the user's next message follows it.
            answered={events.slice(index + 1).some((e) => e.type === "user_message")}
          />
        );
      case "handoff_offer":
        return (
          <HandoffOffer
            key={event.id}
            agent={p.agent}
            model={p.model}
            effort={p.effort ?? null}
            // Only the latest offer can be taken, while the session still waits on it.
            active={index === events.length - 1 && status === "waiting_for_input"}
            onAccept={onAcceptHandoff}
          />
        );
      case "user_message":
        return (
          // Marked in the color of the agent it was sent to.
          <div key={event.id} id={eventAnchor(event.id)} className={`row user-message ${agentClass(event.agent)}`}>
            <span className="prompt-mark">❯</span>
            <div className="user-message-body">
              {p.text && <span className="pre-wrap">{p.text}</span>}
              <MessageAttachments sessionId={sessionId} attachments={messageAttachments(p)} />
            </div>
          </div>
        );
      case "message":
        return (
          <div key={event.id} className="row assistant-message">
            <MarkdownText>{p.text}</MarkdownText>
          </div>
        );
      case "plan":
        return finalPlans.has(event.id) ? <PlanRow key={event.id} items={p.items ?? []} /> : null;
      case "tool_use":
        if (p.name === GENERATE_IMAGE) {
          return (
            <GeneratedImage
              key={event.id}
              sessionId={sessionId}
              chat={chat}
              result={results.get(p.tool_use_id)}
              pending={running}
            />
          );
        }
        return (
          <ToolRow
            key={event.id}
            name={p.name}
            input={p.input}
            projectPath={projectPath}
            result={results.get(p.tool_use_id)}
            denied={denied.has(p.tool_use_id)}
            pending={running}
          >
            {isSubagent(event) && (
              <>
                <div className="tool-label">Steps</div>
                <SubagentSteps
                  steps={steps.get(p.tool_use_id) ?? []}
                  outcomes={outcomes}
                  projectPath={projectPath}
                  running={running}
                />
              </>
            )}
          </ToolRow>
        );
      case "approval_request":
        return (
          <ApprovalCard
            key={event.id}
            sessionId={sessionId}
            request={event}
            resolution={resolutions.get(p.approval_id)}
            live={turnOpen && index > lastTurnEnd}
          />
        );
      case "approval_resolved":
        // The user's answers, timeouts and stops show on their card; Codex's reviewer decides with no card.
        return p.by === "reviewer" ? <ReviewerLine key={event.id} event={event} /> : null;
      case "usage":
        lastUsage = event;
        lastTokens = tokens.get(event.id) ?? NO_TOKENS;
        return null;
      case "question":
        return (
          // A turn paused on an approval (it timed out, the backend stopped, or Codex's reviewer refused) says so.
          <TurnEnd
            key={event.id}
            outcome={p.paused ? "paused" : "question"}
            label={p.paused ? inlineCode(p.text || "Paused. Send a message to continue.") : "Waiting for your answer"}
            files={files}
          >
            <UsageSummary usage={lastUsage} tokens={lastTokens} />
          </TurnEnd>
        );
      case "completed": {
        const denials = p.permission_denials;
        return (
          <TurnEnd
            key={event.id}
            outcome="done"
            label={`Done${denials ? ` · ${denials} action${denials === 1 ? "" : "s"} denied` : ""}`}
            files={files}
          >
            <UsageSummary usage={lastUsage} tokens={lastTokens} />
          </TurnEnd>
        );
      }
      case "limit_reached":
        return (
          <div key={event.id} className="row notice warning">
            {p.simulated ? (
              <>
                Simulated usage limit for {agentName(event.agent)} (<code>HUB_SIMULATE_LIMIT</code> is set). Its turn
                ran normally; the hub treats it as out of usage.
              </>
            ) : (
              <>Usage limit reached{p.resets_at ? `; resets ${new Date(p.resets_at * 1000).toLocaleString()}` : ""}.</>
            )}
          </div>
        );
      case "notice":
        // The agent compacted its own conversation (/compact, or Claude on its own when the context filled).
        if (p.reason === "compacted") {
          // Codex reports only the size before (its compaction call's usage isn't the new size).
          const tokens =
            typeof p.pre_tokens !== "number"
              ? ""
              : typeof p.post_tokens === "number"
                ? ` · ${formatTokens(p.pre_tokens)} → ${formatTokens(p.post_tokens)} tokens`
                : ` · was ${formatTokens(p.pre_tokens)} tokens`;
          return (
            <CompactedRow key={event.id} event={event}>
              {p.trigger === "auto" ? (
                <>
                  <AgentName agent={event.agent} /> compacted the conversation on its own
                </>
              ) : (
                "Conversation compacted"
              )}
              <span className="muted">
                {tokens}
                {/* The local model's /compact: the hub's summary when the model couldn't write one. */}
                {p.by === "hub" ? " · the hub's summary (the local model couldn't write one)" : ""}
              </span>
            </CompactedRow>
          );
        }
        // A note from the hub, such as the local model's conversation being shortened to fit its context.
        return (
          <div key={event.id} className="row notice warning">
            {p.message}
          </div>
        );
      case "error":
        return p.stopped ? (
          <TurnEnd key={event.id} outcome="stopped" label="Stopped" files={files} />
        ) : (
          <div key={event.id} className="row notice error">
            <strong>Error:</strong> {p.message || p.subtype || "Something went wrong"}
            {p.stderr && <pre className="tool-detail">{p.stderr}</pre>}
          </div>
        );
      default:
        // started, tool_result, permission_denied and rate_limit are shown elsewhere.
        return null;
    }
  };
  const rows = events.map((event, index) => {
    const row = renderEvent(event, index);
    const changes = written.get(event.id);
    if (!changes) return row;
    // biome-ignore lint/correctness/useJsxKeyInIterable: placed inside the keyed Fragment below
    const cards = <ChatOutputs changes={changes} />;
    // A row that ends the turn comes after its files; any other event's files follow it.
    return ["completed", "question", "error", "limit_reached"].includes(event.type) ? (
      <Fragment key={event.id}>
        {cards}
        {row}
      </Fragment>
    ) : (
      <Fragment key={event.id}>
        {row}
        {cards}
      </Fragment>
    );
  });

  return (
    <div className="transcript">
      {header}
      {rows}
      {(status === "working" || status === "handing_off") && (
        <div className="row working">
          <span className="spinner" aria-hidden="true" />{" "}
          {status === "handing_off" ? "Writing the handoff brief…" : compacting(events) ? "Compacting…" : "Working…"}
        </div>
      )}
    </div>
  );
}

/** Whether the running turn is a /compact: the last message the user sent starts with it. */
function compacting(events: SessionEvent[]): boolean {
  for (let i = events.length - 1; i >= 0; i--) {
    if (events[i].type === "user_message") return /^\/compact(\s|$)/.test(String(events[i].payload.text ?? "").trim());
  }
  return false;
}
