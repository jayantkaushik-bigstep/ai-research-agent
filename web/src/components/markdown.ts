/*
 * Safe rendering helpers for report markdown (T28). Section content is LLM output written from
 * untrusted web pages (Contract 4), so it renders with react-markdown, `skipHtml` (raw HTML is
 * dropped, never parsed), and only the elements below. Links and images are not on the list:
 * the only URLs a reader can follow are fetched sources from the API (Contract 1), and an
 * injected image or link can't phone home with the page.
 */

/** Elements section markdown may produce. Anything else is unwrapped to its text (or dropped). */
export const ALLOWED_ELEMENTS = [
  "p",
  "br",
  "hr",
  "strong",
  "em",
  "ul",
  "ol",
  "li",
  "blockquote",
  "code",
  "pre",
  "h3",
  "h4",
  "h5",
  "h6",
  // Only created by `rehypeReportMarks` below; raw HTML can't produce them.
  "sup",
  "mark",
];

/** The data attribute (hast property) that marks a `sup` as a citation marker. */
export const CITATION_PROP = "dataCitation";
export const UNVERIFIED_PROP = "dataVerdict";

// Minimal hast shapes: enough for this plugin without depending on @types/hast directly.
interface HastText {
  type: "text";
  value: string;
}
interface HastElement {
  type: "element";
  tagName: string;
  properties: Record<string, unknown>;
  children: HastNode[];
}
type HastNode = HastText | HastElement | { type: "root" | "comment" | "raw" | "doctype" };
type HastParent = { children: HastNode[] } & ({ type: "root" } | HastElement);

const CITATION = /\[(\d+)\]/g;
// Citation text inside these is left alone: a code sample stays verbatim, and a link is unwrapped
// to plain text later anyway.
const SKIP_TAGS = new Set(["a", "code", "pre"]);

function citationNodes(value: string): HastNode[] {
  const out: HastNode[] = [];
  let last = 0;
  for (const match of value.matchAll(CITATION)) {
    if (match.index > last) out.push({ type: "text", value: value.slice(last, match.index) });
    out.push({
      type: "element",
      tagName: "sup",
      properties: { [CITATION_PROP]: match[1] },
      children: [{ type: "text", value: match[0] }],
    });
    last = match.index + match[0].length;
  }
  if (last < value.length) out.push({ type: "text", value: value.slice(last) });
  return out;
}

/** The claim sentence as it appears in the markdown: no citation markers or end punctuation. */
export function claimNeedle(sentence: string): string {
  return sentence
    .replace(CITATION, "")
    .trim()
    .replace(/[\s.!?;:]+$/, "");
}

function textNodes(value: string, needles: string[]): HastNode[] {
  let best: { index: number; needle: string } | null = null;
  for (const needle of needles) {
    const index = value.indexOf(needle);
    // Earliest match wins; at the same start the longer sentence wins, so a prefix can't cut it.
    if (
      index !== -1 &&
      (best === null ||
        index < best.index ||
        (index === best.index && needle.length > best.needle.length))
    ) {
      best = { index, needle };
    }
  }
  if (best === null) return citationNodes(value);
  const end = best.index + best.needle.length;
  return [
    ...citationNodes(value.slice(0, best.index)),
    {
      type: "element",
      tagName: "mark",
      properties: { [UNVERIFIED_PROP]: "unverified" },
      children: citationNodes(best.needle),
    },
    ...textNodes(value.slice(end), needles),
  ];
}

function walk(node: HastParent, needles: string[]) {
  node.children = node.children.flatMap((child) => {
    if (child.type === "text") return textNodes(child.value, needles);
    if (child.type === "element" && !SKIP_TAGS.has(child.tagName)) walk(child, needles);
    return [child];
  });
}

/**
 * Rehype plugin: turns `[n]` into citation `sup` elements and wraps sentences of `unverified`
 * claims in `mark`. A sentence split by formatting isn't matched inline; the section lists every
 * unverified claim separately, so none goes unmarked.
 */
export function rehypeReportMarks(options: { unverified: string[] }) {
  const needles = options.unverified.map(claimNeedle).filter((needle) => needle.length > 0);
  return (tree: HastParent) => walk(tree, needles);
}

interface MdastNode {
  type: string;
  children?: MdastNode[];
}

function dropDefinitions(node: MdastNode) {
  if (!node.children) return;
  node.children = node.children.filter((child) => child.type !== "definition");
  node.children.forEach(dropDefinitions);
}

/**
 * Remark plugin: removes link reference definitions (`[1]: https://…`). Without them every
 * `[1]` stays text and becomes a citation marker, so content can't turn a marker into a link
 * to a URL that was never fetched.
 */
export function remarkDropDefinitions() {
  return (tree: MdastNode) => dropDefinitions(tree);
}

/** The URL, if it is http(s); anything else (javascript:, data:, garbage) is not linkable. */
export function safeHttpUrl(url: string): string | null {
  try {
    const parsed = new URL(url);
    return parsed.protocol === "http:" || parsed.protocol === "https:" ? parsed.href : null;
  } catch {
    return null;
  }
}

/** `S12` → 12, for ordering labels numerically (S10 after S9). */
export function labelNumber(label: string): number {
  const n = Number(label.replace(/^S/, ""));
  return Number.isFinite(n) ? n : Number.MAX_SAFE_INTEGER;
}

/** Hides text visually but keeps it for screen readers (same rules as MUI's `visuallyHidden`). */
export const visuallyHidden = {
  border: 0,
  clip: "rect(0 0 0 0)",
  height: "1px",
  margin: "-1px",
  overflow: "hidden",
  padding: 0,
  position: "absolute",
  whiteSpace: "nowrap",
  width: "1px",
} as const;
