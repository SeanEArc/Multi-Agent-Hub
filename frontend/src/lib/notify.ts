// Telling the user an approval card waits while the window isn't focused (revision 7): a desktop notification (Tauri's
// notification plugin in the desktop app, the browser's Notification API under `npm run dev`) and, in the desktop
// app, a taskbar flash. The next time the window gets focus (a click on the browser notification focuses it; the
// desktop toast's click doesn't), the latest session that asked opens if it still waits.

import { getCurrentWindow, UserAttentionType } from "@tauri-apps/api/window";
import { useEffect, useRef } from "react";
import { type AgentSession, type SessionStatus, SHORT_NAMES } from "../api";
import { inDesktopApp } from "./connection";

/**
 * Notifies when a session starts waiting for an approval while the window isn't focused. Sessions come from the app's
 * polling (the open session's status also refreshes it at once); one notification per wait, none for sessions already
 * waiting when the app loaded.
 */
export function useApprovalAlerts(sessions: AgentSession[], open: (id: string) => void) {
  const seen = useRef(new Map<string, SessionStatus>());
  // The session to open on the next focus (the latest alert's), and the newest open().
  const target = useRef<string | null>(null);
  const opener = useRef(open);
  opener.current = open;

  useEffect(() => {
    const onFocus = () => {
      const id = target.current;
      target.current = null;
      if (id && seen.current.get(id) === "waiting_for_approval") opener.current(id);
    };
    window.addEventListener("focus", onFocus);
    return () => window.removeEventListener("focus", onFocus);
  }, []);

  useEffect(() => {
    const previous = seen.current;
    seen.current = new Map(sessions.map((s) => [s.id, s.status]));
    if (document.hasFocus()) return;
    for (const s of sessions) {
      const was = previous.get(s.id);
      if (s.status === "waiting_for_approval" && was !== undefined && was !== "waiting_for_approval") {
        target.current = s.id;
        void alertApproval(s);
      }
    }
  }, [sessions]);
}

async function alertApproval(session: AgentSession): Promise<void> {
  const card = session.last_event?.type === "approval_request" ? String(session.last_event.payload.title ?? "") : "";
  const title = `${SHORT_NAMES[session.agent] ?? session.agent} needs your approval`;
  const body = card ? `${session.title}: ${card.replaceAll("`", "")}` : session.title;
  try {
    if (inDesktopApp) {
      void getCurrentWindow()
        .requestUserAttention(UserAttentionType.Critical)
        .catch(() => undefined);
      const plugin = await import("@tauri-apps/plugin-notification");
      if ((await plugin.isPermissionGranted()) || (await plugin.requestPermission()) === "granted") {
        plugin.sendNotification({ title, body });
      }
      return;
    }
    if (!("Notification" in window)) return;
    if (Notification.permission === "default") await Notification.requestPermission();
    if (Notification.permission !== "granted") return;
    const notification = new Notification(title, { body, tag: `approval-${session.id}` });
    notification.onclick = () => {
      window.focus();
      notification.close();
    };
  } catch {
    // Notifications refused or unavailable: the status in the sidebar and dashboard still says it.
  }
}
