// Every picture in a session (attached images, agents' output images, generated images) is a `ViewableImage`: a click
// enlarges it in the middle of the window over a blurred backdrop, and right-click offers Save as…, Copy, Edit image
// (adds it to the composer) and Display on side panel.
import { type MouseEvent, type ReactNode, useCallback, useEffect, useLayoutEffect, useRef, useState } from "react";
import { createPortal } from "react-dom";
import { useAttachFiles } from "../../lib/attachments";
import { type PreviewTarget, usePreview } from "../preview/preview";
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
  // An SVG drawing: drawn at the card's and the viewer's full size, as its own size is often small or unset.
  drawing?: boolean;
}

/** A picture in the conversation, with the enlarged view and the right-click menu. */
export function ViewableImage({ url, name, previewTarget, save, className, drawing }: ViewableImageProps) {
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
    try {
      const blob = await (await fetch(url!)).blob();
      // Attachments take PNG, JPEG, GIF and WebP: an SVG drawing goes as a PNG of it.
      const file = ATTACHABLE.has(blob.type)
        ? new File([blob], name, { type: blob.type })
        : new File([await toPng(blob)], `${name.replace(/\.[^.]+$/, "")}.png`, { type: "image/png" });
      attachFiles?.([file]);
      setFlash({ text: "Added to your message", error: false });
    } catch (e) {
      setFlash({ text: `Couldn't add it: ${e instanceof Error ? e.message : String(e)}`, error: true });
    }
  }

  const items: MenuItem[] = [
    { label: "Save as…", onSelect: () => setSaving(true) },
    { label: "Copy", onSelect: () => void copy() },
    ...(attachFiles ? [{ label: "Edit image", onSelect: () => void edit() }] : []),
    ...(preview ? [{ label: "Display on side panel", onSelect: () => preview.show(previewTarget) }] : []),
  ];

  return (
    <span className={`viewable-image${drawing ? " drawing" : ""}${className ? ` ${className}` : ""}`}>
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
        <ImageViewer url={url} name={name} drawing={drawing} onClose={() => setViewing(false)} onContextMenu={openMenu}>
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

const ATTACHABLE = new Set(["image/png", "image/jpeg", "image/gif", "image/webp"]);
// An SVG drawing is converted at least this many pixels on its longer side (its own size is often tiny or unset).
const SVG_PIXELS = 1024;

async function toPng(blob: Blob): Promise<Blob> {
  // An <img> decodes every type the app draws, SVG included (createImageBitmap refuses SVG in Chromium).
  const url = URL.createObjectURL(blob);
  try {
    const image = new Image();
    image.src = url;
    await image.decode();
    // An SVG may report one side or neither: a missing side takes the other's (square when both are unknown).
    const side = image.naturalWidth || image.naturalHeight || SVG_PIXELS;
    const width = image.naturalWidth || side;
    const height = image.naturalHeight || side;
    const scale = blob.type === "image/svg+xml" ? Math.max(1, SVG_PIXELS / Math.max(width, height)) : 1;
    const canvas = document.createElement("canvas");
    canvas.width = Math.round(width * scale);
    canvas.height = Math.round(height * scale);
    canvas.getContext("2d")!.drawImage(image, 0, 0, canvas.width, canvas.height);
    return await new Promise((resolve, reject) =>
      canvas.toBlob(
        (png) => (png ? resolve(png) : reject(new Error("the picture couldn't be converted"))),
        "image/png",
      ),
    );
  } finally {
    URL.revokeObjectURL(url);
  }
}

/** The picture centered and as large as the window allows. Escape, the close button or a click beside it closes. */
export function ImageViewer(props: {
  url: string;
  name: string;
  onClose: () => void;
  onContextMenu?: (e: MouseEvent) => void;
  drawing?: boolean;
  // Shown inside the dialog (the right-click menu while it's open).
  children?: ReactNode;
}) {
  const { url, name, onClose, onContextMenu, drawing, children } = props;
  const dialog = useRef<HTMLDialogElement>(null);

  useEffect(() => {
    dialog.current?.showModal();
  }, []);

  return (
    <dialog
      ref={dialog}
      className={`image-viewer${drawing ? " drawing" : ""}`}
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
