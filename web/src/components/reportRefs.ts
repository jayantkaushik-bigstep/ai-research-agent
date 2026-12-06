import type { Sentiment } from "../api/analysis";
import type { ReportSection, ReportSource } from "../api/reports";
import { labelNumber } from "./markdown";

// What an analysis (RP-38) may point to in the report, and how a ref moves the reader there.

/** The report's sections and sources an analysis may point to. Any other ref is ignored. */
export interface ReportRefs {
  /** Keyed by `sectionKey(id)`. */
  sections: Map<string, ReportSection>;
  /** Keyed by label, `S1..Sn`. */
  sources: Map<string, ReportSource>;
}

/** Section ids match ignoring dashes and case: the API shows dashed UUIDs, the graph uses hex. */
export const sectionKey = (id: string) => id.replace(/-/g, "").toLowerCase();

export function buildRefs(sections: ReportSection[], sources: ReportSource[]): ReportRefs {
  return {
    sections: new Map(sections.map((s) => [sectionKey(s.id), s])),
    sources: new Map(sources.map((s) => [s.label, s])),
  };
}

/** `S2` shows as `[2]`, as in the report text and its reference list. */
export const sourceMarker = (label: string) => `[${label.replace(/^S/, "")}]`;

/** Orders by label number, so `S10` comes after `S9`. */
export const labelSort = (a: { label: string }, b: { label: string }) =>
  labelNumber(a.label) - labelNumber(b.label);

/** Element ids set by SectionView (its heading) and ReferenceList (the list item). */
export const sectionTargetId = (sectionId: string) => `section-${sectionId}-title`;
export const sourceTargetId = (label: string) => `ref-${label}`;

/** Fired when a target isn't on the open view; the report page opens the view that has it. */
export const REVEAL_EVENT = "report:reveal";

/** Scrolls to a section heading or reference and moves focus there, so keyboard users follow. */
export function goTo(elementId: string) {
  const target = document.getElementById(elementId);
  if (!target) {
    window.dispatchEvent(new CustomEvent(REVEAL_EVENT, { detail: elementId }));
    return;
  }
  const reduceMotion = window.matchMedia?.("(prefers-reduced-motion: reduce)").matches;
  target.scrollIntoView?.({
    behavior: reduceMotion ? "auto" : "smooth",
    block: "start",
  });
  target.focus({ preventScroll: true });
}

const SENTIMENTS: Record<Sentiment, true> = {
  positive: true,
  neutral: true,
  negative: true,
};

/** Labels are a closed set; anything else from the API is skipped. */
export const isSentiment = (value: unknown): value is Sentiment =>
  typeof value === "string" && Object.hasOwn(SENTIMENTS, value);
