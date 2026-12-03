import { useEffect, useRef, useState, type FormEvent } from "react";
import { FolderPicker } from "./FolderPicker";

/** Save as…: a folder from the hub's own folder picker plus a file name. The desktop app has no native save
 * dialog, and the backend runs on this PC, so it makes the copy (`onSave` gets the full path, returns where it went).
 * Used for agents' output files and generated images. */
export function SaveCopyDialog(props: {
  label: string;
  name: string;
  onSave: (destination: string) => Promise<string>;
  onClose: () => void;
}) {
  const { label, onSave, onClose } = props;
  const dialog = useRef<HTMLDialogElement>(null);
  const [folder, setFolder] = useState("");
  const [name, setName] = useState(props.name);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [saved, setSaved] = useState<string | null>(null);

  useEffect(() => {
    dialog.current?.showModal();
  }, []);

  async function submit(e: FormEvent) {
    e.preventDefault();
    if (!folder.trim() || !name.trim()) return;
    setBusy(true);
    setError(null);
    try {
      const separator = /[\\/]$/.test(folder.trim()) ? "" : "\\";
      setSaved(await onSave(`${folder.trim()}${separator}${name.trim()}`));
    } catch (err) {
      setError(err instanceof Error ? err.message : String(err));
    } finally {
      setBusy(false);
    }
  }

  return (
    <dialog ref={dialog} className="dialog" onClose={onClose}>
      <form onSubmit={submit}>
        <h2>Save a copy</h2>
        <p className="muted small">{label}</p>
        <div className="field">
          <span>Folder</span>
          <FolderPicker value={folder} onChange={setFolder} recent={[]} />
        </div>
        <label>
          File name
          <input value={name} onChange={(e) => setName(e.target.value)} spellCheck={false} />
        </label>
        {saved && <div className="hint">Saved to {saved}</div>}
        {error && <div className="composer-error">{error}</div>}
        <div className="dialog-actions">
          <button type="button" className="button" onClick={() => dialog.current?.close()}>
            {saved ? "Close" : "Cancel"}
          </button>
          <button type="submit" className="button primary" disabled={busy || !folder.trim() || !name.trim()}>
            {saved ? "Save again" : "Save"}
          </button>
        </div>
      </form>
    </dialog>
  );
}
