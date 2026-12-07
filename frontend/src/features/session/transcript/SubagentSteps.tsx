import type { SessionEvent } from "../../../api";
import { MarkdownText } from "../../../components/MarkdownText";
import type { ToolOutcomes } from "../../../lib/progress";
import { ToolRow } from "./ToolRow";

/** A subagent's own messages and tool calls, in order. */
export function SubagentSteps(props: {
  steps: SessionEvent[];
  outcomes: ToolOutcomes;
  projectPath: string;
  running: boolean;
}) {
  const { steps, outcomes, projectPath, running } = props;
  if (steps.length === 0) return <p className="muted small subagent-steps">No steps yet.</p>;
  return (
    <div className="subagent-steps">
      {steps.map((event) =>
        event.type === "message" ? (
          <div key={event.id} className="row assistant-message">
            <MarkdownText>{event.payload.text}</MarkdownText>
          </div>
        ) : (
          <ToolRow
            key={event.id}
            name={event.payload.name}
            input={event.payload.input}
            projectPath={projectPath}
            result={outcomes.results.get(event.payload.tool_use_id)}
            denied={outcomes.denied.has(event.payload.tool_use_id)}
            pending={running}
          />
        ),
      )}
    </div>
  );
}
