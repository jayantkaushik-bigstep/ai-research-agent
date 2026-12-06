import Box from "@mui/material/Box";
import Button from "@mui/material/Button";
import Drawer from "@mui/material/Drawer";
import IconButton from "@mui/material/IconButton";
import Typography from "@mui/material/Typography";
import useMediaQuery from "@mui/material/useMediaQuery";
import { alpha, useTheme } from "@mui/material/styles";
import { useState } from "react";
import { Link as RouterLink, Outlet, useLocation } from "react-router";

import { ACCENT } from "../app/theme";
import { MenuIcon, PlusIcon, SparkIcon } from "./icons";
import { ReportHistory } from "./ReportHistory";

const SIDEBAR_WIDTH = 272;

function Brand() {
  return (
    <Box
      component={RouterLink}
      to="/"
      sx={{
        display: "flex",
        alignItems: "center",
        gap: 1.25,
        textDecoration: "none",
        color: "text.primary",
      }}
    >
      <Box
        aria-hidden="true"
        sx={{
          width: 28,
          height: 28,
          borderRadius: "50%",
          bgcolor: ACCENT,
          color: "#fff",
          display: "grid",
          placeItems: "center",
        }}
      >
        <SparkIcon sx={{ fontSize: 17 }} />
      </Box>
      <Typography
        component="span"
        sx={{ fontWeight: 600, letterSpacing: "-0.01em" }}
      >
        ResearchPilot
      </Typography>
    </Box>
  );
}

function SidebarContent({ onNavigate }: { onNavigate?: () => void }) {
  return (
    <Box
      component="nav"
      aria-label="Reports"
      sx={{
        display: "flex",
        flexDirection: "column",
        height: "100%",
        p: 1.5,
        gap: 1.5,
      }}
    >
      <Box sx={{ px: 1, py: 0.75 }}>
        <Brand />
      </Box>
      <Button
        component={RouterLink}
        to="/"
        onClick={onNavigate}
        variant="outlined"
        startIcon={<PlusIcon />}
        sx={{ justifyContent: "flex-start", borderRadius: 3 }}
      >
        New research
      </Button>
      <Typography
        variant="caption"
        color="text.secondary"
        sx={{ px: 1.5, mt: 1, fontWeight: 600, letterSpacing: "0.04em" }}
      >
        Recent
      </Typography>
      <Box sx={{ flex: 1, overflowY: "auto", mx: -0.5, px: 0.5 }}>
        <ReportHistory onNavigate={onNavigate} />
      </Box>
    </Box>
  );
}

/** The app shell: a history sidebar on the left (a drawer on small screens) and the page. */
export function AppLayout() {
  const theme = useTheme();
  const wide = useMediaQuery(theme.breakpoints.up("md"));
  const [open, setOpen] = useState(false);
  const { pathname } = useLocation();
  const [lastPath, setLastPath] = useState(pathname);
  if (pathname !== lastPath) {
    setLastPath(pathname);
    if (open) setOpen(false);
  }

  const sidebarSx = {
    width: SIDEBAR_WIDTH,
    boxSizing: "border-box",
    bgcolor: (t: { palette: { sidebar: string } }) => alpha(t.palette.sidebar, 0.82),
    backdropFilter: "blur(14px)",
    borderRight: 1,
    borderColor: "divider",
  } as const;

  return (
    <Box sx={{ display: "flex", minHeight: "100vh" }}>
      {wide ? (
        <Drawer
          variant="permanent"
          open
          PaperProps={{ sx: sidebarSx }}
          sx={{ width: SIDEBAR_WIDTH }}
        >
          <SidebarContent />
        </Drawer>
      ) : (
        <Drawer
          variant="temporary"
          open={open}
          onClose={() => setOpen(false)}
          ModalProps={{ keepMounted: false }}
          PaperProps={{ sx: sidebarSx }}
        >
          <SidebarContent onNavigate={() => setOpen(false)} />
        </Drawer>
      )}
      <Box
        sx={{ flex: 1, minWidth: 0, display: "flex", flexDirection: "column" }}
      >
        {!wide && (
          <Box
            component="header"
            sx={{
              display: "flex",
              alignItems: "center",
              gap: 1,
              px: 1.5,
              py: 1,
              borderBottom: 1,
              borderColor: "divider",
            }}
          >
            <IconButton aria-label="Open menu" onClick={() => setOpen(true)}>
              <MenuIcon />
            </IconButton>
            <Brand />
          </Box>
        )}
        <Box
          component="main"
          sx={{ flex: 1, px: { xs: 2, md: 5 }, py: { xs: 3, md: 5 } }}
        >
          <Box sx={{ maxWidth: 1000, mx: "auto" }}>
            <Outlet />
          </Box>
        </Box>
      </Box>
    </Box>
  );
}
