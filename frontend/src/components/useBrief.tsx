import { type ReactNode, useState } from "react";
import { api } from "../api";
import { MarkdownText } from "./MarkdownText";

/** A "View brief" button and the brief it shows, loaded the first time it is opened. */
export function useBrief(sessionId: string, stintId: number | null): { button: ReactNode; panel: ReactNode } {
  const [brief, setBrief] = useState<string | null>(null);
  const [open, setOpen] = useState(false);
  const [error, setError] = useState<string | null>(null);

  async function toggle() {
    setOpen(!open);
    if (brief === null && stintId !== null) {
      try {
        setBrief((await api.getStint(sessionId, stintId)).brief ?? "");
      } catch (e) {
        setError(e instanceof Error ? e.message : String(e));
      }
    }
  }

  return {
    button: (
      <button type="button" className="button subtle" onClick={() => void toggle()} aria-expanded={open}>
        {open ? "Hide brief" : "View brief"}
      </button>
    ),
    panel: open && (
      <div className="handoff-brief">
        {error ? (
          <span className="muted">{error}</span>
        ) : brief === null ? (
          <span className="muted">Loading…</span>
        ) : (
          <MarkdownText>{brief}</MarkdownText>
        )}
      </div>
    ),
  };
}
