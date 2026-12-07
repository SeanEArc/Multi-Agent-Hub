import { useCallback, useEffect, useState } from "react";
import { type AgentSession, api, type HubSettings, type ProgressLayout } from "./api";
import { BackendBanner } from "./components/BackendBanner";
import { Dashboard } from "./features/dashboard/Dashboard";
import { Sidebar } from "./features/dashboard/Sidebar";
import { NewChatView } from "./features/session/NewChatView";
import { SessionView } from "./features/session/SessionView";
import { SettingsDialog } from "./features/settings/SettingsDialog";
import { SkillsDialog } from "./features/settings/SkillsDialog";
import { inDesktopApp } from "./lib/connection";
import { useApprovalAlerts } from "./lib/notify";

const SELECTED_KEY = "hub.selectedSession";
// The dashboard polls often; with a session open, that session streams live and the rest poll slower.
const DASHBOARD_POLL_MS = 5000;
const POLL_MS = 20000;

export function App() {
  const [sessions, setSessions] = useState<AgentSession[]>([]);
  const [selectedId, setSelectedId] = useState<string | null>(() => readSelected());
  // A new session before its first message, shown instead of the selected session or the dashboard.
  const [drafting, setDrafting] = useState(false);
  const [editingSettings, setEditingSettings] = useState(false);
  const [editingSkills, setEditingSkills] = useState(false);
  const [backendDown, setBackendDown] = useState(false);

  const refresh = useCallback(async () => {
    try {
      setSessions(await api.listSessions());
      setBackendDown(false);
    } catch {
      setBackendDown(true);
    }
  }, []);

  const selected = sessions.find((s) => s.id === selectedId) ?? null;

  function select(id: string | null) {
    setDrafting(false);
    setSelectedId(id);
  }

  // A card waiting while the window isn't focused: a notification, and focusing the app opens that session.
  useApprovalAlerts(sessions, select);

  function startNew() {
    setSelectedId(null);
    setDrafting(true);
  }

  // Hub settings, for the progress layout; the settings dialog loads its own copy.
  const [settings, setSettings] = useState<HubSettings | null>(null);
  const loadSettings = useCallback(() => {
    api.getSettings().then(setSettings, () => undefined);
  }, []);
  useEffect(loadSettings, [loadSettings]);

  async function changeLayout(progress_layout: ProgressLayout) {
    if (!settings) return;
    setSettings({ ...settings, progress_layout });
    try {
      setSettings(await api.putSettings({ ...settings, progress_layout }));
    } catch {
      loadSettings();
    }
  }

  // The sidebar and dashboard poll so every session's status stays current.
  useEffect(() => {
    void refresh();
    const timer = setInterval(() => void refresh(), selected ? POLL_MS : DASHBOARD_POLL_MS);
    return () => clearInterval(timer);
  }, [refresh, selected === null]);

  useEffect(() => {
    try {
      if (selectedId) localStorage.setItem(SELECTED_KEY, selectedId);
      else localStorage.removeItem(SELECTED_KEY);
    } catch {
      // storage unavailable; selection just won't be remembered
    }
  }, [selectedId]);

  return (
    <div className="app">
      <Sidebar
        sessions={sessions}
        selectedId={selectedId}
        drafting={drafting}
        onSelect={select}
        onNew={startNew}
        onSettings={() => setEditingSettings(true)}
        onSkills={() => setEditingSkills(true)}
      />
      <main className="main">
        {inDesktopApp && <BackendBanner unreachable={backendDown} />}
        {backendDown && !inDesktopApp && (
          <div className="banner error">
            Can't reach the backend. Start it with <code>uv run python -m app.main</code> in the <code>backend</code>{" "}
            folder.
          </div>
        )}
        {drafting ? (
          <NewChatView
            settings={settings}
            // Sessions come newest first, so the Set keeps that order.
            recentProjects={[...new Set(sessions.filter((s) => !s.chat).map((s) => s.project_path))]}
            onCreated={async (id) => {
              await refresh();
              select(id);
            }}
          />
        ) : selected ? (
          <SessionView
            key={selected.id}
            session={selected}
            onChanged={() => void refresh()}
            settings={settings}
            onDeleted={() => {
              setSelectedId(null);
              void refresh();
            }}
            layout={settings?.progress_layout ?? "panel"}
            onLayoutChange={(layout) => void changeLayout(layout)}
          />
        ) : (
          <Dashboard sessions={sessions} onSelect={select} onNew={startNew} />
        )}
      </main>

      {editingSkills && <SkillsDialog onClose={() => setEditingSkills(false)} />}
      {editingSettings && (
        <SettingsDialog
          onClose={() => {
            setEditingSettings(false);
            loadSettings();
          }}
        />
      )}
    </div>
  );
}

function readSelected(): string | null {
  try {
    return localStorage.getItem(SELECTED_KEY);
  } catch {
    return null;
  }
}
