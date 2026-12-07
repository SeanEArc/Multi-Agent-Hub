// Files agents wrote to the session's outputs folder (backend/app/files/outputs.py): a list in the side panel, and cards in
// the transcript where each file was created or edited. Both have Preview, Open and Save as….
import { createContext, type ReactNode, useContext, useEffect, useMemo, useState } from "react";
import { api, type OutputFile } from "../../api";
import { kindOf, sizeText, useApiBlob, useObjectUrl } from "../../lib/attachments";
import { outputPreview, outputUrl, usePreview } from "../preview/preview";
import { svgBlob, VISUAL_BYTES, visualKind } from "../preview/visuals";
import { BADGES } from "./Attachments";
import { ViewableImage } from "./ImageViewer";
import type { OutputChange } from "./outputs";
import { SaveCopyDialog } from "./SaveCopyDialog";

interface OutputsState {
  sessionId: string;
  files: OutputFile[];
  saveAs: (file: OutputFile) => void;
}

const OutputsContext = createContext<OutputsState | null>(null);

export function useOutputs(): OutputsState | null {
  return useContext(OutputsContext);
}

/** The outputs folder's files, loaded again whenever `refreshKey` changes. */
export function useOutputList(sessionId: string, refreshKey: string): OutputFile[] {
  const [files, setFiles] = useState<OutputFile[]>([]);
  useEffect(() => {
    let current = true;
    api.listOutputs(sessionId).then(
      (list) => current && setFiles(list),
      () => undefined, // an older backend has no outputs: show nothing
    );
    return () => {
      current = false;
    };
  }, [sessionId, refreshKey]);
  return files;
}

/** Gives the side panel and the transcript the session's files, and holds their Save as dialog. */
export function OutputsProvider({
  sessionId,
  files,
  children,
}: {
  sessionId: string;
  files: OutputFile[];
  children: ReactNode;
}) {
  const [saving, setSaving] = useState<OutputFile | null>(null);
  return (
    <OutputsContext.Provider value={{ sessionId, files, saveAs: setSaving }}>
      {children}
      {saving && (
        <SaveCopyDialog
          label={saving.name}
          name={saving.name.split("/").at(-1) ?? saving.name}
          onSave={async (destination) => (await api.saveOutput(sessionId, saving.name, destination)).path}
          onClose={() => setSaving(null)}
        />
      )}
    </OutputsContext.Provider>
  );
}

/** The side panel's list, newest first. */
export function OutputFiles() {
  const outputs = useOutputs();
  if (!outputs?.files.length) return null;
  const newestFirst = [...outputs.files].sort((a, b) => b.modified - a.modified);
  return (
    <details className="outputs-panel" open>
      <summary>
        Files from agents <span className="muted">· {newestFirst.length}</span>
      </summary>
      <ul className="outputs-list">
        {newestFirst.map((file) => (
          <li key={file.name} className="output-row" title={file.path}>
            <OutputDetails file={file} />
          </li>
        ))}
      </ul>
    </details>
  );
}

// A turn can write many files (a page image each): the rest show on request.
const CHAT_CARDS = 4;

/** In the transcript: the files a tool call (or the turn's end) created or edited. */
export function ChatOutputs({ changes }: { changes: OutputChange[] }) {
  const outputs = useOutputs();
  const [all, setAll] = useState(false);
  if (!outputs) return null;
  const shown = all ? changes : changes.slice(0, CHAT_CARDS);
  return (
    <div className="row chat-outputs">
      {shown.map((change) => {
        const file = outputs.files.find((f) => f.name === change.name);
        return (
          <div key={change.name} className="output-row chat-output" title={file?.path}>
            {file && (kindOf(file.name) === "image" || visualKind(file.name) === "svg") && (
              <OutputImage sessionId={outputs.sessionId} file={file} />
            )}
            {file ? (
              <OutputDetails file={file} change={change.change} />
            ) : (
              <>
                <span className="output-name">{change.name}</span>
                <span className="muted output-details">{change.change}</span>
              </>
            )}
          </div>
        );
      })}
      {changes.length > CHAT_CARDS && (
        <button
          type="button"
          className="button subtle chat-outputs-more"
          onClick={() => setAll(!all)}
          aria-expanded={all}
        >
          {all ? "Show fewer" : `Show ${changes.length - CHAT_CARDS} more`}
        </button>
      )}
    </div>
  );
}

// Larger pictures are shown by name only (attached images are capped at the same size).
const INLINE_IMAGE_BYTES = 20 * 1024 * 1024;

function OutputImage({ sessionId, file }: { sessionId: string; file: OutputFile }) {
  // Revision 9: an SVG drawing (Claude's) is an image too; the API sends it as a download, so it is typed here.
  const svg = visualKind(file.name) === "svg";
  // The time makes an overwritten picture load again; the backend ignores it.
  const path =
    file.size > (svg ? VISUAL_BYTES : INLINE_IMAGE_BYTES)
      ? null
      : `${outputUrl(sessionId, file.name)}&v=${file.modified}`;
  const { blob } = useApiBlob(path);
  const url = useObjectUrl(useMemo(() => (blob && svg ? svgBlob(blob) : blob), [blob, svg]));
  if (!url) return null;
  // Click to enlarge; right-click for Save as…, Copy, Edit image and the side panel.
  return (
    <div className="chat-output-image">
      <ViewableImage
        url={url}
        name={file.name.split("/").at(-1) ?? file.name}
        previewTarget={outputPreview(sessionId, file)}
        drawing={svg}
        save={async (destination) => (await api.saveOutput(sessionId, file.name, destination)).path}
      />
    </div>
  );
}

/** One file's badge, name, details and buttons. `change` says what happened to it, in the transcript. */
function OutputDetails({ file, change }: { file: OutputFile; change?: OutputChange["change"] }) {
  const outputs = useOutputs();
  const preview = usePreview();
  const [error, setError] = useState<string | null>(null);
  const kind = kindOf(file.name);
  const visual = visualKind(file.name);
  if (!outputs) return null;
  const { sessionId, saveAs } = outputs;

  async function open() {
    setError(null);
    try {
      await api.openOutput(sessionId, file.name);
    } catch (e) {
      setError(e instanceof Error ? e.message : String(e));
    }
  }

  const time = new Date(file.modified * 1000).toLocaleTimeString([], { hour: "2-digit", minute: "2-digit" });
  return (
    <>
      <span className={`attach-badge kind-${visual === "svg" ? "image" : (kind ?? "text")}`}>
        {visual ? visual.toUpperCase() : kind ? BADGES[kind] : "FILE"}
      </span>
      <span className="output-name">{file.name}</span>
      {/* Size and time are the latest version's, so the transcript says only what was done. */}
      <span className="muted output-details">{change ?? `${sizeText(file.size)} · ${time}`}</span>
      {error && <span className="attach-error">{error}</span>}
      <span className="output-actions">
        {preview && (
          <button
            type="button"
            className="button subtle"
            onClick={() => preview.show(outputPreview(sessionId, file))}
            title="Show it in the preview pane"
          >
            Preview
          </button>
        )}
        <button
          type="button"
          className="button subtle"
          onClick={() => void open()}
          title="Open with its app (scripts are shown in Explorer)"
        >
          Open
        </button>
        <button type="button" className="button subtle" onClick={() => saveAs(file)}>
          Save as…
        </button>
      </span>
    </>
  );
}
