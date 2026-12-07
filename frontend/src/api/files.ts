// Attachments, files agents wrote (outputs), links and Office.
import type { Attachment } from "../lib/attachments";
import { apiFetch } from "../lib/connection";
import { ApiError, errorMessage, request } from "./client";

/** A file an agent wrote to the session's outputs folder (backend/app/files/outputs.py). */
export interface OutputFile {
  // Relative to the outputs folder, with forward slashes.
  name: string;
  size: number;
  modified: number;
  path: string;
}

/** Whether Microsoft Office passed the hub's test conversion (backend/app/files/office.py). */
export interface OfficeStatus {
  status: "found" | "not found" | "checking";
  version: string | null;
  word: boolean;
  excel: boolean;
  error: string | null;
  checked_at: number | null;
}

export const filesApi = {
  // The raw file is the body, so it streams with no multipart encoding; answers once the text copy is made.
  uploadAttachment: async (id: string, file: File): Promise<Attachment> => {
    const response = await apiFetch(`/api/sessions/${id}/attachments?${new URLSearchParams({ name: file.name })}`, {
      method: "POST",
      headers: { "Content-Type": file.type || "application/octet-stream" },
      body: file,
    });
    if (!response.ok) {
      const body = await response.json().catch(() => null);
      throw new ApiError(response.status, errorMessage(response, body));
    }
    return response.json();
  },
  discardAttachment: (id: string, attachmentId: string) =>
    request<void>(`/sessions/${id}/attachments/${attachmentId}`, { method: "DELETE" }),
  // Opens the file with its own app on this PC (code and scripts are shown in Explorer instead).
  openAttachment: (id: string, attachmentId: string) =>
    request<{ action: "opened" | "revealed" }>(`/sessions/${id}/attachments/${attachmentId}/open`, { method: "POST" }),
  // Save as… for an attachment (a generated image's card): a copy at a full path the user chose.
  saveAttachment: (id: string, attachmentId: string, destination: string) =>
    request<{ path: string }>(`/sessions/${id}/attachments/${attachmentId}/save`, {
      method: "POST",
      body: JSON.stringify({ destination }),
    }),
  // A copy in the folder the session's agents work in, never replacing a file there (not for chats).
  saveAttachmentToProject: (id: string, attachmentId: string) =>
    request<{ path: string }>(`/sessions/${id}/attachments/${attachmentId}/save-to-project`, { method: "POST" }),
  listOutputs: (id: string) => request<OutputFile[]>(`/sessions/${id}/outputs`),
  // Opens an agent's file with its own app (scripts and code are shown in Explorer instead).
  openOutput: (id: string, name: string) =>
    request<{ action: "opened" | "revealed" }>(`/sessions/${id}/outputs/open`, {
      method: "POST",
      body: JSON.stringify({ name }),
    }),
  // Save as…: a copy at a full path the user chose.
  saveOutput: (id: string, name: string, destination: string) =>
    request<{ path: string }>(`/sessions/${id}/outputs/save`, {
      method: "POST",
      body: JSON.stringify({ name, destination }),
    }),
  // A web link from a previewed document, opened in the default browser by the backend (desktop app).
  openLink: (url: string) => request<void>("/links/open", { method: "POST", body: JSON.stringify({ url }) }),
  office: () => request<OfficeStatus>("/office"),
  // Runs the test conversion now; waits until it has finished (up to a minute).
  checkOffice: () => request<OfficeStatus>("/office/check", { method: "POST" }),
};
