import { type ReactNode, useState } from "react";
import type { SessionEvent } from "../../../api";
import { agentClass } from "../../../components/AgentBadge";
import { MarkdownText } from "../../../components/MarkdownText";

/** A compaction divider, with the summary the conversation continues from when the hub has it (the local model's). */
export function CompactedRow({ event, children }: { event: SessionEvent; children: ReactNode }) {
  const [open, setOpen] = useState(false);
  const summary = typeof event.payload.summary === "string" ? event.payload.summary : null;
  return (
    <div className={`row handoff compacted ${agentClass(event.agent)}`}>
      <div className="handoff-line">
        <span>{children}</span>
        {summary !== null && (
          <button type="button" className="button subtle" onClick={() => setOpen(!open)} aria-expanded={open}>
            {open ? "Hide summary" : "View summary"}
          </button>
        )}
      </div>
      {open && summary !== null && (
        <div className="handoff-brief">
          <MarkdownText>{summary}</MarkdownText>
        </div>
      )}
    </div>
  );
}
