// Approval cards in the transcript (revision 7): what an agent asks to do outside the folder, answered by the user.
import { Fragment, type ReactNode, useState } from "react";
import { type AgentKind, ApiError, type ApprovalDecision, api, type SessionEvent, SHORT_NAMES } from "../../../api";
import { AgentName, agentClass } from "../../../components/AgentBadge";

interface CardProps {
  sessionId: string;
  // The `approval_request` event.
  request: SessionEvent;
  // Its `approval_resolved` payload, once answered (by the user, a timeout or Stop).
  resolution?: Record<string, any>;
  // The turn that asked is still open, so the request may still wait for an answer.
  live: boolean;
}

/**
 * A pending card: what the agent wants (`title`), why (`reason`), the command or path, and the answers the card
 * offers. Answered, or no longer waiting (an old card after a restart), it is one line saying who answered.
 */
export function ApprovalCard({ sessionId, request, resolution, live }: CardProps) {
  const p = request.payload;
  const choices: string[] = Array.isArray(p.choices) ? p.choices : ["allow", "deny"];
  const rule = typeof p.detail?.rule === "string" ? p.detail.rule : null;
  const [sent, setSent] = useState(false);
  const [error, setError] = useState<string | null>(null);

  if (resolution || !live) {
    const allowed = resolution?.decision === "allow" || resolution?.decision === "allow_session";
    return (
      <ApprovalLine
        dot={allowed ? "done" : "denied"}
        label={resolution ? answeredLabel(resolution) : "Not answered"}
        arg={plain(p.title)}
      >
        <ApprovalDetail payload={p} />
      </ApprovalLine>
    );
  }

  async function answer(decision: ApprovalDecision) {
    setSent(true);
    setError(null);
    try {
      await api.answerApproval(sessionId, p.approval_id, decision);
    } catch (e) {
      // Already settled (timed out, stopped or answered elsewhere): its approval_resolved event is on its way.
      if (e instanceof ApiError && e.status === 409) return;
      setError(e instanceof Error ? e.message : String(e));
      setSent(false);
    }
  }

  return (
    <div className={`row approval-card ${agentClass(request.agent)}`} role="group" aria-label="Approval request">
      <div className="approval-head">
        <span className="approval-mark" aria-hidden="true">
          ?
        </span>
        <span>
          <AgentName agent={request.agent} short /> wants to {inlineCode(lowerFirst(p.title || "do something"))}
        </span>
      </div>
      {p.reason && <p className="approval-reason pre-wrap">{p.reason}</p>}
      <ApprovalDetail payload={p} />
      <div className="approval-actions">
        <button type="button" className="button primary" disabled={sent} onClick={() => void answer("allow")}>
          Allow once
        </button>
        {choices.includes("allow_session") && (
          <button type="button" className="button" disabled={sent} onClick={() => void answer("allow_session")}>
            {rule ? (
              <>
                Allow <code>{rule}</code> for this session
              </>
            ) : (
              "Allow for this session"
            )}
          </button>
        )}
        <button type="button" className="button danger" disabled={sent} onClick={() => void answer("deny")}>
          Deny
        </button>
      </div>
      {error && <span className="hint warning">{error}</span>}
    </div>
  );
}

/** Codex's reviewer decided on its own (Auto): one small line, its rationale on hover or click. */
export function ReviewerLine({ event }: { event: SessionEvent }) {
  const p = event.payload;
  const name = SHORT_NAMES[event.agent as AgentKind] ?? event.agent;
  const verdict = p.status === "timedOut" ? "timed out" : p.decision === "allow" ? "approved" : "denied";
  const label = `${name}'s reviewer ${verdict}${p.risk ? `: ${p.risk} risk` : ""}`;
  const command = typeof p.command === "string" ? p.command : Array.isArray(p.command) ? p.command.join(" ") : "";
  return (
    <ApprovalLine
      dot={p.decision === "allow" ? "done" : "denied"}
      label={label}
      arg={command}
      title={p.rationale}
      small
    >
      {command && (
        <>
          <div className="tool-label">Command</div>
          <pre className="tool-detail">{command}</pre>
        </>
      )}
      <div className="tool-label">Rationale</div>
      <p className="approval-reason pre-wrap">{p.rationale || "The reviewer gave none."}</p>
    </ApprovalLine>
  );
}

/** "You allowed", "You allowed for this session", "You denied", "Timed out" or "Denied when stopped". */
export function answeredLabel(resolution: Record<string, any>): string {
  if (resolution.by === "timeout") return "Timed out";
  if (resolution.by === "stop") return "Denied when stopped";
  if (resolution.decision === "allow_session") return "You allowed for this session";
  return resolution.decision === "allow" ? "You allowed" : "You denied";
}

/** A one-line row in the look of a tool call, opening to show more. */
function ApprovalLine(props: {
  dot: "done" | "denied";
  label: string;
  arg: string;
  title?: string;
  small?: boolean;
  children: ReactNode;
}) {
  const { dot, label, arg, title, small, children } = props;
  const [open, setOpen] = useState(false);
  return (
    <div className={`row tool approval-line${small ? " small" : ""}`} title={title || undefined}>
      <button type="button" className="tool-summary" onClick={() => setOpen(!open)} aria-expanded={open}>
        <span className={`tool-dot tool-${dot}`} aria-hidden="true" />
        <span className="tool-name">{label}</span>
        <span className="tool-arg">{arg}</span>
        <span className="tool-toggle" aria-hidden="true">
          {open ? "▾" : "▸"}
        </span>
      </button>
      {open && <div className="tool-body">{children}</div>}
    </div>
  );
}

/** The command, path or input a card is about, in monospace. */
function ApprovalDetail({ payload }: { payload: Record<string, any> }) {
  const detail: Record<string, any> = payload.detail ?? {};
  const input: Record<string, any> = detail.input && typeof detail.input === "object" ? detail.input : {};
  const parts: { label: string; text: string }[] = [];
  const command = detail.command ?? input.command;
  if (typeof command === "string" && command) parts.push({ label: "Command", text: command });
  const paths = [
    detail.path,
    input.file_path,
    input.notebook_path,
    ...(Array.isArray(detail.paths) ? detail.paths : []),
  ];
  const shownPaths = paths.filter((v): v is string => typeof v === "string" && !!v);
  if (shownPaths.length) parts.push({ label: shownPaths.length > 1 ? "Paths" : "Path", text: shownPaths.join("\n") });
  const web = input.url ?? input.query;
  if (typeof web === "string" && web) parts.push({ label: input.url ? "Address" : "Search", text: web });
  if (detail.server) parts.push({ label: "Tool", text: `${detail.tool || "tool"} (${detail.server})` });
  // Anything else (an MCP tool's arguments, a tool the hub has no layout for): the input as it is.
  if (!parts.length || (detail.server && Object.keys(input).length)) {
    if (Object.keys(input).length) parts.push({ label: "Input", text: JSON.stringify(input, null, 2) });
  }
  return (
    <>
      {parts.map((part) => (
        <Fragment key={part.label}>
          <div className="tool-label">{part.label}</div>
          <pre className="tool-detail">{part.text}</pre>
        </Fragment>
      ))}
    </>
  );
}

/** Text with `backticked` parts as inline code (titles such as "Run `git push`"). */
export function inlineCode(text: string): ReactNode {
  return text.split("`").map((part, i) => (i % 2 ? <code key={i}>{part}</code> : <Fragment key={i}>{part}</Fragment>));
}

function plain(text: unknown): string {
  return typeof text === "string" ? text.replaceAll("`", "") : "";
}

function lowerFirst(text: string): string {
  return text.charAt(0).toLowerCase() + text.slice(1);
}
