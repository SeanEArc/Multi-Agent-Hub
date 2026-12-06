import { Fragment, type ReactNode } from "react";
import type { SessionEvent } from "../../../api";
import { formatTokenCount, TOKENS_TITLE, type TokenCount } from "../../history/history";

type TurnOutcome = "done" | "question" | "paused" | "stopped";
const TURN_END_MARKS: Record<TurnOutcome, string> = { done: "✓", question: "?", paused: "‖", stopped: "■" };

/** The line that closes a turn: how it ended and how many files it edited, then its usage. */
export function TurnEnd(props: { outcome: TurnOutcome; label: ReactNode; files: number; children?: ReactNode }) {
  const { outcome, label, files, children } = props;
  return (
    <div className={`row turn-end ${outcome}`}>
      <span className="turn-end-label">
        <span className="turn-end-mark" aria-hidden="true">
          {TURN_END_MARKS[outcome]}
        </span>
        <span>{label}</span>
        {files > 0 && (
          <span className="muted">
            · {files} file{files === 1 ? "" : "s"} edited
          </span>
        )}
      </span>
      {children}
    </div>
  );
}

/** `tokens` is this turn's own count, shown for every agent so they can be compared. */
export function UsageSummary({ usage, tokens }: { usage: SessionEvent | null; tokens: TokenCount }) {
  if (!usage) return null;
  const { cost_usd, num_turns, duration_ms } = usage.payload;

  const parts = [
    typeof cost_usd === "number" ? (
      // biome-ignore lint/correctness/useJsxKeyInIterable: keyed by the Fragment it's placed in
      <span title="What this turn would cost at API prices. Subscription use is not billed per turn.">
        ${cost_usd.toFixed(4)}
      </span>
    ) : null,
    // biome-ignore lint/correctness/useJsxKeyInIterable: keyed by the Fragment it's placed in
    tokens.total ? <span title={TOKENS_TITLE}>{formatTokenCount(tokens)}</span> : null,
    num_turns ? `${num_turns} step${num_turns === 1 ? "" : "s"}` : null,
    duration_ms ? `${(duration_ms / 1000).toFixed(1)}s` : null,
  ].filter(Boolean);
  return (
    <span className="muted">
      {parts.map((part, i) => (
        <Fragment key={i}>
          {i > 0 && " · "}
          {part}
        </Fragment>
      ))}
    </span>
  );
}
