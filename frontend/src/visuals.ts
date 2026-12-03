// Revision 9: drawings agents write as code (Claude has no image generator). SVG draws as an <img> (an image runs no
// scripts and loads nothing outside it); HTML draws only in the preview pane, in a frame with every sandbox flag off,
// after `sanitizeHtml`. The API still sends both as downloads (backend/app/api/outputs.py, ACTIVE_SUFFIXES): the
// Blob with the right type is made here. Tested against a hostile corpus in Edge under the desktop app's CSP
// (docs/architecture/frontend.md, "Drawings").

export type VisualKind = "svg" | "html";

/** Drawn up to this size (a larger file falls back to the text copy and Open). */
export const VISUAL_BYTES = 5 * 1024 * 1024;

export function visualKind(name: string): VisualKind | null {
  const lower = name.toLowerCase();
  if (lower.endsWith(".svg")) return "svg";
  if (lower.endsWith(".html") || lower.endsWith(".htm")) return "html";
  return null;
}

/** The bytes as an SVG image (the API sends them as octet-stream, which an <img> won't draw). */
export function svgBlob(blob: Blob): Blob {
  return blob.type === "image/svg+xml" ? blob : new Blob([blob], { type: "image/svg+xml" });
}

// The frame's own policy, a second layer under the sandbox and the app's CSP: nothing loads but inline styles and
// data: images.
export const FRAME_CSP = "default-src 'none'; style-src 'unsafe-inline'; img-src data:";

// Elements removed with their content: anything that runs, loads, frames, redirects or sets the base URL, and the
// ones the HTML parser reads as raw text or keeps out of the tree (where a second parse could read them differently).
const DROPPED = [
  "script",
  "iframe",
  "frame",
  "frameset",
  "object",
  "embed",
  "applet",
  "portal",
  "fencedframe",
  "base",
  "link",
  "meta",
  "noscript",
  "noembed",
  "noframes",
  "xmp",
  "plaintext",
  "template",
  "slot",
  "audio",
  "video",
  "track",
  "source",
  "picture",
  "discard",
].join(",");
// Attributes that navigate, submit, load or name a window. `href` and `src` have their own rules below.
const DROPPED_ATTRIBUTES = new Set([
  "action",
  "formaction",
  "ping",
  "target",
  "formtarget",
  "download",
  "srcset",
  "imagesrcset",
  "poster",
  "background",
  "lowsrc",
  "dynsrc",
  "data",
  "codebase",
  "archive",
  "longdesc",
  "usemap",
  "manifest",
  "srcdoc",
  "http-equiv",
  "itemtype",
  "xml:base",
  "xmlns:xlink",
  "is",
]);
// SVG animation elements that could set a link or source after the page is drawn (SMIL runs without scripts).
const ANIMATIONS = new Set(["set", "animate", "animatetransform", "animatemotion", "animatecolor"]);
// Matched on the name without spaces or a namespace prefix (`xlink:href`, `x:href`); harmless ones (width,
// stroke-width, fill) keep animating.
const ACTIVE_ANIMATION = /^(?:href|src|action|formaction|target|style|class|id)$|^on/i;
const SVG_NS = "http://www.w3.org/2000/svg";
// Characters a browser ignores inside a URL's scheme ("java\tscript:"), stripped before a value is checked.
// biome-ignore lint/suspicious/noControlCharactersInRegex: matching control characters is the point
const IGNORED = /[\u0000- \u007f-\u009f]/g;

// Pages with more tags than this show their source: Chromium's parser slows sharply on deep nesting (200,000 nested
// divs in 2 MB froze the window for over a minute), and a drawing never needs so many.
export const MAX_TAGS = 20_000;
// Formatting start tags the parser rebuilds after every block that interrupts them (the "adoption agency"): 1,000
// open <b> before 1,000 divs grew to a million elements from 25 KB and froze the window for minutes.
export const MAX_FORMATTING = 500;
const FORMATTING = /<(?:a|b|big|code|em|font|i|nobr|s|small|strike|strong|tt|u)[\s>/]/gi;

/** The text of an HTML file: a UTF-16 byte-order mark, else a `<meta charset>` (or content-type) in its first 1 KB,
 * else UTF-8 (Blob.text() always reads UTF-8, and the sanitized copy says utf-8). */
export async function htmlText(blob: Blob): Promise<string> {
  const bytes = new Uint8Array(await blob.arrayBuffer());
  if (bytes[0] === 0xff && bytes[1] === 0xfe) return new TextDecoder("utf-16le").decode(bytes);
  if (bytes[0] === 0xfe && bytes[1] === 0xff) return new TextDecoder("utf-16be").decode(bytes);
  const head = new TextDecoder("latin1").decode(bytes.subarray(0, 1024));
  const label = /<meta[^>]+charset\s*=\s*["']?([\w-]+)/i.exec(head)?.[1];
  try {
    return new TextDecoder(label ?? "utf-8").decode(bytes);
  } catch {
    return new TextDecoder("utf-8").decode(bytes); // an unknown label
  }
}

/** A static copy of an HTML page, safe to draw in `<iframe sandbox="" srcdoc>`, or null when the page doesn't
 * settle under a second parse (a parser trick), or has more than MAX_TAGS tags or MAX_FORMATTING formatting tags;
 * the pane then shows its source. Links keep their text
 * but lose their target, so no click (left, middle, Ctrl or Shift) leaves the frame: the shell would hand a
 * middle-clicked link to the default browser even from a sandboxed frame. */
export function sanitizeHtml(html: string): string | null {
  if ((html.match(/<[a-z!/?]/gi)?.length ?? 0) > MAX_TAGS) return null;
  if ((html.match(FORMATTING)?.length ?? 0) > MAX_FORMATTING) return null;
  let current = cleanOnce(html);
  for (let pass = 0; pass < 3; pass++) {
    const again = cleanOnce(current);
    if (again === current) return current;
    current = again;
  }
  return null;
}

function cleanOnce(html: string): string {
  const doc = new DOMParser().parseFromString(html, "text/html");
  doc.querySelectorAll(DROPPED).forEach((node) => {
    node.remove();
  });
  for (const element of Array.from(doc.querySelectorAll("*"))) {
    const name = element.localName.toLowerCase();
    const animated = (element.getAttribute("attributeName") ?? "").trim().replace(/^.*:/, "");
    // An animated value with url() (filter, mask, clip-path) would make the browser try to load it.
    const values = ["from", "to", "by", "values"].map((a) => element.getAttribute(a) ?? "").join(" ");
    if (ANIMATIONS.has(name) && (!animated || ACTIVE_ANIMATION.test(animated) || /url\s*\(/i.test(values))) {
      element.remove();
      continue;
    }
    for (const attribute of Array.from(element.attributes)) {
      if (!keep(element, name, attribute.name.toLowerCase(), attribute.value)) element.removeAttributeNode(attribute);
    }
  }
  const head = doc.head;
  const csp = doc.createElement("meta");
  csp.httpEquiv = "Content-Security-Policy";
  csp.content = FRAME_CSP;
  const charset = doc.createElement("meta");
  charset.setAttribute("charset", "utf-8");
  head.prepend(charset, csp);
  return `<!doctype html>\n${doc.documentElement.outerHTML}`;
}

function keep(element: Element, name: string, attribute: string, value: string): boolean {
  if (attribute.startsWith("on") || DROPPED_ATTRIBUTES.has(attribute)) return false;
  const bare = attribute.replace(/^.*:/, ""); // xlink:href, or any prefix
  const plain = value.replace(IGNORED, "").toLowerCase();
  if (bare === "href") {
    // Only an SVG reference inside the page (`<use href="#logo">`, a gradient), never a link: a link with any
    // target, `#x` included, can be middle-clicked out of the frame.
    if (element.namespaceURI !== SVG_NS || name === "a") return false;
    return plain.startsWith("#") || (name === "image" && plain.startsWith("data:image/"));
  }
  if (attribute === "src") return name === "img" && plain.startsWith("data:image/");
  // `style` may hold url(): the CSP blocks those loads, so styles stay as written.
  return !(plain.startsWith("javascript:") || plain.startsWith("vbscript:"));
}
