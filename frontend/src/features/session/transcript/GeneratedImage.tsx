// An image an agent generated (revision 5: Codex's `imageGeneration` items, a `GenerateImage` tool call). The backend
// copies the picture into the session's attachments and puts it on the tool result (`image.attachment`), so it is
// shown like any picture in the session (`ViewableImage`: click to enlarge; right-click for Save as…, Copy, Edit image
// and the side panel). Edits are asked in words, or with Edit image; a handoff sends the newest ones to the next agent
// (`app.handoff.recent_images`).
import { useState } from "react";
import { api, type SessionEvent } from "../../../api";
import { type Attachment, useAttachmentUrl } from "../../../lib/attachments";
import { attachmentPreview } from "../../preview/preview";
import { ViewableImage } from "../ImageViewer";

interface ImageResult {
  attachment?: Attachment;
  revised_prompt?: string | null;
  failure?: string;
  resets_at?: number | null;
}

interface Props {
  sessionId: string;
  // A chat has no project folder to save into.
  chat: boolean;
  result?: SessionEvent;
  // The turn is still running, so a card with no result is being made.
  pending: boolean;
}

export function GeneratedImage({ sessionId, chat, result, pending }: Props) {
  const p = result?.payload;
  const image: ImageResult = p?.image ?? {};
  const attachment = image.attachment;
  const state = !result ? (pending ? "running" : "stopped") : p?.stopped ? "stopped" : p?.is_error ? "failed" : "done";
  const prompt = image.revised_prompt;

  return (
    <div className={`row generated-image ${state}`}>
      <div className="generated-image-head">
        <span className={`tool-dot tool-${state === "stopped" ? "failed" : state}`} aria-hidden="true" />
        <span className="tool-name">Image</span>
        <span className="muted generated-image-status">{statusText(state, image, p?.content)}</span>
      </div>
      {state === "running" && (
        <div className="generated-image-placeholder" aria-label="Generating the image">
          <span className="spinner" aria-hidden="true" />
        </div>
      )}
      {attachment && <Picture sessionId={sessionId} attachment={attachment} />}
      {prompt && (
        <details className="generated-image-prompt">
          <summary className="muted small">Prompt used</summary>
          <p className="small">{prompt}</p>
        </details>
      )}
      {attachment && <Actions sessionId={sessionId} chat={chat} attachment={attachment} />}
    </div>
  );
}

function statusText(state: string, image: ImageResult, content: unknown): string {
  if (state === "running") return "Generating…";
  if (state === "stopped") return "Cancelled";
  if (state === "done") return image.attachment ? image.attachment.name : "";
  if (image.failure === "usage_limit") {
    const resets = image.resets_at ? `; resets ${new Date(image.resets_at * 1000).toLocaleString()}` : "";
    return `The image generation limit is reached${resets}`;
  }
  return typeof content === "string" && content ? content : "Couldn't make the image";
}

function Picture({ sessionId, attachment }: { sessionId: string; attachment: Attachment }) {
  return (
    <ViewableImage
      url={useAttachmentUrl(sessionId, attachment.id)}
      name={attachment.name}
      previewTarget={attachmentPreview(sessionId, attachment)}
      save={async (destination) => (await api.saveAttachment(sessionId, attachment.id, destination)).path}
      className="generated-image-picture"
    />
  );
}

/** Save to project (Save as… and the rest are on the picture's right-click menu). A chat has no project. */
function Actions({ sessionId, chat, attachment }: { sessionId: string; chat: boolean; attachment: Attachment }) {
  const [note, setNote] = useState<{ text: string; error: boolean } | null>(null);
  const [busy, setBusy] = useState(false);
  if (chat) return null;

  async function saveToProject() {
    setBusy(true);
    setNote(null);
    try {
      const { path } = await api.saveAttachmentToProject(sessionId, attachment.id);
      setNote({ text: `Saved to ${path}`, error: false });
    } catch (e) {
      setNote({ text: e instanceof Error ? e.message : String(e), error: true });
    } finally {
      setBusy(false);
    }
  }

  return (
    <>
      <div className="output-actions generated-image-actions">
        <button
          type="button"
          className="button subtle"
          disabled={busy}
          onClick={() => void saveToProject()}
          title="Copy it into the project folder"
        >
          Save to project
        </button>
      </div>
      {note && <div className={note.error ? "attach-error" : "hint"}>{note.text}</div>}
    </>
  );
}
