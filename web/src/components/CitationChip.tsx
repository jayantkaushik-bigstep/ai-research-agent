import Chip from "@mui/material/Chip";

import type { ChatCitation } from "../api/chat";
import { safeHttpUrl } from "./markdown";

/**
 * One citation of a chat answer: the report section the passage came from and its source's
 * `[n]`. The chip opens the source in a new tab; a source URL that isn't http(s) stays plain text.
 * Chips are built only from the answer's `citations` event, never from markers in the text.
 */
export function CitationChip({ citation }: { citation: ChatCitation }) {
  // `S2` shows as `[2]`, as in the report text and its reference list.
  const label = `${citation.section_title} · [${citation.source_label.replace(/^S/, "")}]`;
  const href = safeHttpUrl(citation.source_url);

  if (!href) {
    return <Chip size="small" variant="outlined" label={label} title="Source link unavailable" />;
  }
  const host = new URL(href).host;
  return (
    <Chip
      size="small"
      variant="outlined"
      color="primary"
      clickable
      component="a"
      href={href}
      target="_blank"
      rel="noopener noreferrer"
      label={label}
      aria-label={`Source ${citation.source_label} (section ${citation.section_title}), opens ${host} in a new tab`}
    />
  );
}
