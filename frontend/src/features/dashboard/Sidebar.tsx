import { type AgentSession, sessionModel } from "../../api";
import { AgentName } from "../../components/AgentBadge";
import { StatusDot } from "../../components/StatusBadge";
import { folderName } from "../../lib/format";

interface Props {
  sessions: AgentSession[];
  selectedId: string | null;
  // A new session is open, before its first message.
  drafting: boolean;
  onSelect: (id: string | null) => void;
  onNew: () => void;
  onSettings: () => void;
  onSkills: () => void;
}

export function Sidebar({ sessions, selectedId, drafting, onSelect, onNew, onSettings, onSkills }: Props) {
  return (
    <aside className="sidebar">
      <div className="sidebar-header">
        <span className="brand">Multi-Agent Hub</span>
      </div>
      <button type="button" className="button primary new-session" onClick={onNew} aria-pressed={drafting}>
        + New session
      </button>
      <button
        type="button"
        className={`session-item dashboard-link${selectedId === null && !drafting ? " selected" : ""}`}
        onClick={() => onSelect(null)}
      >
        All sessions
      </button>
      <nav className="session-list" aria-label="Sessions">
        {sessions.length === 0 && <p className="muted small">No sessions yet.</p>}
        {sessions.map((session) => (
          <button
            type="button"
            key={session.id}
            className={`session-item${session.id === selectedId ? " selected" : ""}`}
            onClick={() => onSelect(session.id)}
          >
            <StatusDot status={session.status} />
            <span className="session-item-text">
              <span className="session-item-title">{session.title}</span>
              <span className="session-item-meta">
                <AgentName agent={session.agent} short /> ({sessionModel(session)}) ·{" "}
                {session.chat ? "Chat" : folderName(session.project_path)}
              </span>
            </span>
          </button>
        ))}
      </nav>
      <div className="sidebar-footer">
        <button type="button" className="button subtle sidebar-settings" onClick={onSkills}>
          Skills
        </button>
        <button type="button" className="button subtle sidebar-settings" onClick={onSettings}>
          Settings
        </button>
      </div>
    </aside>
  );
}
