import type { SessionEvent } from "../../../api";
import { AgentName, agentClass } from "../../../components/AgentBadge";
import { useBrief } from "../../../components/useBrief";
import { agentName, REASONS } from "../../../lib/format";
import { eventAnchor } from "./eventAnchor";

export function HandoffDivider({
  sessionId,
  event,
  answered,
}: {
  sessionId: string;
  event: SessionEvent;
  answered: boolean;
}) {
  const brief = useBrief(sessionId, event.stint_id);
  const p = event.payload;
  // Older events lack these: they always carried a brief and started a turn.
  const withBrief = p.brief !== false;
  // A switch without a brief that still passed the user's own earlier messages.
  const messagesOnly = !withBrief && p.messages === true;
  const shown = withBrief || messagesOnly;
  const waiting = p.waiting === true && !answered;
  const manual = p.reason === "manual";
  // The hub's earlier /compact (before revision 4), still in older sessions: the same agent started a fresh
  // conversation from the hub's summary.
  if (p.command === "compact") {
    return (
      <div id={eventAnchor(event.id)} className={`row handoff ${agentClass(p.to_agent)}`}>
        <div className="handoff-line">
          <span>
            Conversation compacted
            <span className="muted">
              {" · "}
              <AgentName agent={p.to_agent} />
              {" continues from the hub's summary"}
              {waiting ? " with your next message" : ""}
            </span>
          </span>
          {brief.button}
        </div>
        {brief.panel}
      </div>
    );
  }
  return (
    // The line takes the color of the agent that takes over.
    <div id={eventAnchor(event.id)} className={`row handoff ${agentClass(p.to_agent)}`}>
      <div className="handoff-line">
        <span>
          {manual ? (
            <>
              Switched to <AgentName agent={p.to_agent} />
            </>
          ) : (
            <>
              <AgentName agent={p.from_agent} /> → <AgentName agent={p.to_agent} />
            </>
          )}
          <span className="muted">
            {p.model ? ` (${p.model})` : ""}
            {manual
              ? p.from_agent
                ? ` · from ${agentName(p.from_agent)}`
                : ""
              : ` · ${REASONS[p.reason] ?? p.reason}`}
            {withBrief ? "" : messagesOnly ? ", your messages only" : ", no brief"}
            {waiting ? " · waiting for your message" : ""}
          </span>
        </span>
        {shown && brief.button}
      </div>
      {shown && brief.panel}
    </div>
  );
}
