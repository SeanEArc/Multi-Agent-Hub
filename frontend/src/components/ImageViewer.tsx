// Every picture in a session (attached images, agents' output images, generated images) is a `ViewableImage`: a click
// enlarges it in the middle of the window over a blurred backdrop, and right-click offers Save as…, Copy, Edit image
// (adds it to the composer) and Display on side panel.
import { useCallback, useEffect, useLayoutEffect, useRef, useState, type MouseEvent, type ReactNode } from "react";
import { createPortal } from "react-dom";
import { useAttachFiles } from "../attachments";
import { usePreview, type PreviewTarget } from "../preview";
import { SaveCopyDialog } from "./SaveCopyDialog";

interface ViewableImageProps {
  // The picture's blob URL (loaded through apiFetch); null while it loads.
  url: string | null;
  name: string;
  // What Display on side panel shows.
  previewTarget: PreviewTarget;
  // Save as…: copies it to the full path chosen and returns where it went.
  save: (destination: string) => Promise<string>;
  className?: string;
}

/** A picture in the conversation, with the enlarged view and the right-click menu. */
export function ViewableImage({ url, name, previewTarget, save, className }: ViewableImageProps) {
  const preview = usePreview();
  const attachFiles = useAttachFiles();
  const [viewing, setViewing] = useState(false);
  const [menu, setMenu] = useState<{ x: number; y: number } | null>(null);
  const [saving, setSaving] = useState(false);
  const [flash, setFlash] = useState<{ text: string; error: boolean } | null>(null);
  const closeMenu = useCallback(() => setMenu(null), []);

  useEffect(() => {
    if (!flash) return;
    const timer = window.setTimeout(() => setFlash(null), flash.error ? 5000 : 1800);
    return () => window.clearTimeout(timer);
  }, [flash]);

  function openMenu(e: MouseEvent) {
    if (!url) return;
    e.preventDefault();
    setMenu({ x: e.clientX, y: e.clientY });
  }

  async function copy() {
    try {
      await copyImage(await (await fetch(url!)).blob());
      setFlash({ text: "Copied", error: false });
    } catch (e) {
      setFlash({ text: `Couldn't copy: ${e instanceof Error ? e.message : String(e)}`, error: true });
    }
  }

  async function edit() {
    const blob = await (await fetch(url!)).blob();
    attachFiles?.([new File([blob], name, { type: blob.type || "image/png" })]);
    setFlash({ text: "Added to your message", error: false });
  }

  const items: MenuItem[] = [
    { label: "Save as…", onSelect: () => setSaving(true) },
    { label: "Copy", onSelect: () => void copy() },
    ...(attachFiles ? [{ label: "Edit image", onSelect: () => void edit() }] : []),
    ...(preview ? [{ label: "Display on side panel", onSelect: () => preview.show(previewTarget) }] : []),
  ];

  return (
    <span className={`viewable-image${className ? ` ${className}` : ""}`}>
      <button
        type="button"
        className="attach-image"
        title={`${name} · click to enlarge, right-click for more`}
        disabled={!url}
        onClick={() => setViewing(true)}
        onContextMenu={openMenu}
      >
        {url ? <img src={url} alt={name} /> : <span className="attach-image-placeholder muted">{name}</span>}
      </button>
      {flash && (
        <span className={`image-flash${flash.error ? " error" : ""}`} role="status">
          {flash.text}
        </span>
      )}
      {viewing && url && (
        <ImageViewer url={url} name={name} onClose={() => setViewing(false)} onContextMenu={openMenu}>
          {/* Inside the viewer: it is in the top layer, above anything put in <body>. */}
          {menu && <ContextMenu x={menu.x} y={menu.y} items={items} onClose={closeMenu} inline />}
        </ImageViewer>
      )}
      {menu && !viewing && <ContextMenu x={menu.x} y={menu.y} items={items} onClose={closeMenu} />}
      {saving && <SaveCopyDialog label={name} name={name} onSave={save} onClose={() => setSaving(false)} />}
    </span>
  );
}

/** The clipboard takes PNG images; any other type is drawn onto a canvas and copied as PNG. */
async function copyImage(blob: Blob): Promise<void> {
  const png = blob.type === "image/png" ? blob : await toPng(blob);
  await navigator.clipboard.write([new ClipboardItem({ "image/png": png })]);
}

async function toPng(blob: Blob): Promise<Blob> {
  const bitmap = await createImageBitmap(blob);
  const canvas = document.createElement("canvas");
  canvas.width = bitmap.width;
  canvas.height = bitmap.height;
  canvas.getContext("2d")!.drawImage(bitmap, 0, 0);
  bitmap.close();
  return new Promise((resolve, reject) =>
    canvas.toBlob((png) => (png ? resolve(png) : reject(new Error("the picture couldn't be converted"))), "image/png"),
  );
}

/** The picture centered and as large as the window allows. Escape, the close button or a click beside it closes. */
export function ImageViewer(props: {
  url: string;
  name: string;
  onClose: () => void;
  onContextMenu?: (e: MouseEvent) => void;
  // Shown inside the dialog (the right-click menu while it's open).
  children?: ReactNode;
}) {
  const { url, name, onClose, onContextMenu, children } = props;
  const dialog = useRef<HTMLDialogElement>(null);

  useEffect(() => {
    dialog.current?.showModal();
  }, []);

  return (
    <dialog
      ref={dialog}
      className="image-viewer"
      aria-label={name}
      onClose={onClose}
      // A click on the dialog itself is beside the picture (the picture and the button are its children).
      onClick={(e) => {
        if (e.target === e.currentTarget) dialog.current?.close();
      }}
    >
      <img src={url} alt={name} onContextMenu={onContextMenu} />
      <button type="button" className="image-viewer-close" aria-label="Close" onClick={() => dialog.current?.close()}>
        ×
      </button>
      {children}
    </dialog>
  );
}

export interface MenuItem {
  label: string;
  onSelect: () => void;
}

/** A right-click menu at (x, y), kept inside the window. Closes on a choice, Escape, a click elsewhere or a scroll.
 * Put in <body> unless `inline` (inside a modal dialog, which sits above <body>). */
export function ContextMenu(props: { x: number; y: number; items: MenuItem[]; onClose: () => void; inline?: boolean }) {
  const { x, y, items, onClose, inline } = props;
  const menu = useRef<HTMLDivElement>(null);
  const [position, setPosition] = useState({ left: x, top: y });

  useLayoutEffect(() => {
    const el = menu.current;
    if (!el) return;
    const { width, height } = el.getBoundingClientRect();
    setPosition({
      left: Math.max(4, Math.min(x, window.innerWidth - width - 4)),
      top: Math.max(4, Math.min(y, window.innerHeight - height - 4)),
    });
    el.querySelector("button")?.focus();
  }, [x, y]);

  useEffect(() => {
    const away = (e: PointerEvent) => {
      if (!menu.current?.contains(e.target as Node)) onClose();
    };
    const key = (e: KeyboardEvent) => {
      if (e.key !== "Escape") return;
      // Only the menu closes, not a dialog it sits in.
      e.preventDefault();
      e.stopPropagation();
      onClose();
    };
    window.addEventListener("pointerdown", away, true);
    window.addEventListener("keydown", key, true);
    window.addEventListener("scroll", onClose, true);
    window.addEventListener("resize", onClose);
    window.addEventListener("blur", onClose);
    return () => {
      window.removeEventListener("pointerdown", away, true);
      window.removeEventListener("keydown", key, true);
      window.removeEventListener("scroll", onClose, true);
      window.removeEventListener("resize", onClose);
      window.removeEventListener("blur", onClose);
    };
  }, [onClose]);

  const element = (
    <div ref={menu} className="context-menu" role="menu" style={position} onContextMenu={(e) => e.preventDefault()}>
      {items.map((item) => (
        <button
          key={item.label}
          type="button"
          role="menuitem"
          className="context-menu-item"
          onClick={() => {
            onClose();
            item.onSelect();
          }}
        >
          {item.label}
        </button>
      ))}
    </div>
  );
  return inline ? element : createPortal(element, document.body);
}
