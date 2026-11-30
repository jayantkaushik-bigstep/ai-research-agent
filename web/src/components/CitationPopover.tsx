import Link from "@mui/material/Link";
import Popover from "@mui/material/Popover";
import Typography from "@mui/material/Typography";
import { type MouseEvent, useId, useState } from "react";

import type { ReportSource } from "../api/reports";
import { safeHttpUrl, visuallyHidden } from "./markdown";

/**
 * A `[n]` marker. With a known source it is a button that opens a popover with the source's
 * title, domain and URL; a marker whose label the report doesn't have stays plain, flagged text.
 */
export function CitationPopover({ n, source }: { n: string; source: ReportSource | undefined }) {
  const [anchor, setAnchor] = useState<HTMLElement | null>(null);
  const titleId = useId();

  if (!source) {
    return (
      <Typography
        component="span"
        variant="inherit"
        color="error"
        title="Unknown source"
        data-testid="unknown-citation"
      >
        [{n}]
        <span style={visuallyHidden}> (citation to an unknown source)</span>
      </Typography>
    );
  }

  const href = safeHttpUrl(source.url);
  const title = source.title || source.domain;
  return (
    <>
      <Link
        component="button"
        type="button"
        variant="inherit"
        underline="hover"
        aria-label={`Citation ${n}: ${title}`}
        aria-haspopup="dialog"
        aria-expanded={anchor !== null}
        onClick={(event: MouseEvent<HTMLElement>) => setAnchor(event.currentTarget)}
        sx={{ verticalAlign: "baseline" }}
      >
        [{n}]
      </Link>
      <Popover
        open={anchor !== null}
        anchorEl={anchor}
        onClose={() => setAnchor(null)}
        anchorOrigin={{ vertical: "bottom", horizontal: "left" }}
        slotProps={{
          paper: {
            role: "dialog",
            "aria-labelledby": titleId,
            sx: { p: 2, maxWidth: 420 },
          },
        }}
      >
        <Typography id={titleId} variant="subtitle2" component="p">
          {title}
        </Typography>
        <Typography variant="body2" color="text.secondary">
          {source.label} · {source.domain}
        </Typography>
        <Typography variant="body2" sx={{ wordBreak: "break-all", mt: 1 }}>
          {href ? (
            <Link href={href} target="_blank" rel="noopener noreferrer">
              {source.url}
            </Link>
          ) : (
            source.url
          )}
        </Typography>
      </Popover>
    </>
  );
}
