import Alert from "@mui/material/Alert";
import Box from "@mui/material/Box";
import CircularProgress from "@mui/material/CircularProgress";
import Drawer from "@mui/material/Drawer";
import IconButton from "@mui/material/IconButton";
import List from "@mui/material/List";
import ListItemButton from "@mui/material/ListItemButton";
import ListItemText from "@mui/material/ListItemText";
import { alpha } from "@mui/material/styles";
import Typography from "@mui/material/Typography";
import { diffWords } from "diff";
import { useId, useState } from "react";

import { type SectionVersion, useGetSectionVersionsQuery } from "../api/reports";
import { visuallyHidden } from "./markdown";

/** Word diff of two versions' markdown source, shown as plain text (React escapes it). */
function VersionDiff({ before, after }: { before: string; after: string }) {
  return (
    <Box
      data-testid="version-diff"
      sx={{ whiteSpace: "pre-wrap", fontFamily: "monospace", fontSize: 14, lineHeight: 1.6 }}
    >
      {diffWords(before, after).map((part, i) => {
        if (part.added) {
          return (
            <Box
              component="ins"
              key={i}
              sx={{
                bgcolor: (t) => alpha(t.palette.success.main, 0.2),
                color: "inherit",
                textDecoration: "none",
              }}
            >
              <Box component="span" sx={visuallyHidden}>
                [added:
              </Box>
              {part.value}
              <Box component="span" sx={visuallyHidden}>
                ]
              </Box>
            </Box>
          );
        }
        if (part.removed) {
          return (
            <Box
              component="del"
              key={i}
              sx={{ bgcolor: (t) => alpha(t.palette.error.main, 0.2), color: "inherit" }}
            >
              <Box component="span" sx={visuallyHidden}>
                [removed:
              </Box>
              {part.value}
              <Box component="span" sx={visuallyHidden}>
                ]
              </Box>
            </Box>
          );
        }
        return <span key={i}>{part.value}</span>;
      })}
    </Box>
  );
}

function VersionDetail({ versions, selected }: { versions: SectionVersion[]; selected: number }) {
  const index = versions.findIndex((v) => v.version === selected);
  const current = versions[index];
  if (!current) return null;
  const previous = index > 0 ? versions[index - 1] : undefined;
  return (
    <Box sx={{ mt: 2 }}>
      <Typography variant="subtitle1" component="h3">
        {previous
          ? `Changes from version ${previous.version} to ${current.version}`
          : `Version ${current.version} (first version)`}
      </Typography>
      {current.change_request && (
        <Typography variant="body2" color="text.secondary" sx={{ mb: 1 }}>
          Requested change: {current.change_request}
        </Typography>
      )}
      {previous ? (
        <VersionDiff before={previous.content} after={current.content} />
      ) : (
        <Typography sx={{ whiteSpace: "pre-wrap" }}>{current.content}</Typography>
      )}
    </Box>
  );
}

/** Version history of one section, with a word diff of each version against the one before. */
export function VersionDrawer({
  reportId,
  sectionId,
  sectionTitle,
  open,
  onClose,
}: {
  reportId: string;
  sectionId: string;
  sectionTitle: string;
  open: boolean;
  onClose: () => void;
}) {
  const titleId = useId();
  // Fetch on first open only, and keep the data while the drawer slides closed.
  const [opened, setOpened] = useState(open);
  if (open && !opened) setOpened(true);
  const { data, isLoading, isError } = useGetSectionVersionsQuery(
    { reportId, sectionId },
    { skip: !opened },
  );
  const versions = [...(data ?? [])].sort((a, b) => a.version - b.version);
  // null = the latest version; reset on close so the drawer reopens on the latest.
  const [picked, setPicked] = useState<number | null>(null);
  const selected = picked ?? versions.at(-1)?.version ?? null;
  const close = () => {
    setPicked(null);
    onClose();
  };

  return (
    <Drawer
      anchor="right"
      open={open}
      onClose={close}
      PaperProps={{
        role: "dialog",
        "aria-labelledby": titleId,
        sx: { width: { xs: "100%", sm: 560 }, p: 3 },
      }}
    >
      <Box sx={{ display: "flex", alignItems: "center", justifyContent: "space-between" }}>
        <Typography id={titleId} variant="h6" component="h2">
          History: {sectionTitle}
        </Typography>
        <IconButton aria-label="Close version history" onClick={close}>
          <span aria-hidden="true">×</span>
        </IconButton>
      </Box>
      {isLoading && <CircularProgress aria-label="Loading versions" sx={{ mt: 2 }} />}
      {isError && (
        <Alert severity="error" sx={{ mt: 2 }}>
          Could not load the version history.
        </Alert>
      )}
      {versions.length > 0 && selected !== null && (
        <>
          <List dense aria-label="Versions">
            {[...versions].reverse().map((v) => (
              <ListItemButton
                key={v.version}
                selected={v.version === selected}
                aria-current={v.version === selected ? "true" : undefined}
                onClick={() => setPicked(v.version)}
              >
                <ListItemText
                  primary={`Version ${v.version}`}
                  secondary={v.change_request ?? new Date(v.created_at).toLocaleString()}
                />
              </ListItemButton>
            ))}
          </List>
          <VersionDetail versions={versions} selected={selected} />
        </>
      )}
    </Drawer>
  );
}
