import { alpha, createTheme } from "@mui/material/styles";

export type ColorMode = "light" | "dark";

/** Brand accent as an `sx` palette path: lavender in dark, forest green in light. */
export const ACCENT = "secondary.main";

const SERIF = '"Instrument Serif", Georgia, "Times New Roman", serif';
const SANS =
  '"Inter Variable", "Inter", system-ui, -apple-system, "Segoe UI", sans-serif';

/**
 * Dark mode is "Obsidian": matte near-black surfaces, hairline borders and a lavender accent,
 * with a faint grid and glow behind the page ("Neural Lab" and "Aurora"). Light mode is
 * "Editorial": warm ivory paper and a deep green accent. Page and report headings use a serif.
 * Inter is bundled, so it all works offline. `sidebar`, `bubble` and `glow` are on the palette.
 */
export function makeTheme(mode: ColorMode) {
  const dark = mode === "dark";
  const accent = dark ? "#9B87F5" : "#345B49";
  const border = dark ? "#272A33" : "#E5E2DB";
  const grid = dark ? "rgba(155,135,245,0.05)" : "rgba(52,91,73,0.05)";
  return createTheme({
    palette: {
      mode,
      primary: dark
        ? { main: "#9B87F5", contrastText: "#0D0E12" }
        : { main: "#345B49", contrastText: "#FFFFFF" },
      secondary: { main: accent },
      background: dark
        ? { default: "#0D0E12", paper: "#15171C" }
        : { default: "#F8F7F4", paper: "#FFFFFF" },
      text: dark
        ? { primary: "#F4F4F5", secondary: "#A1A1AA" }
        : { primary: "#242424", secondary: "#5F5E5A" },
      divider: border,
      sidebar: dark ? "#0A0B0E" : "#F1EFEA",
      bubble: dark ? "#1B1D24" : "#EFEDE7",
      glow: dark ? "#22D3EE" : "#345B49",
    },
    shape: { borderRadius: 12 },
    typography: {
      fontFamily: SANS,
      h4: { fontFamily: SERIF, fontWeight: 400, fontSize: "2.25rem", letterSpacing: "-0.01em" },
      h5: { fontFamily: SERIF, fontWeight: 400, fontSize: "1.75rem" },
      h6: { fontFamily: SERIF, fontWeight: 400, fontSize: "1.35rem" },
      body1: { lineHeight: 1.75 },
      button: { textTransform: "none", fontWeight: 500 },
    },
    components: {
      MuiCssBaseline: {
        styleOverrides: {
          body: {
            WebkitFontSmoothing: "antialiased",
            backgroundAttachment: "fixed",
            // Aurora glows at two corners over a faint Neural Lab grid.
            backgroundImage: [
              `radial-gradient(60rem 40rem at 10% -10%, ${alpha(accent, dark ? 0.14 : 0.08)}, transparent 60%)`,
              `radial-gradient(50rem 36rem at 100% 0%, ${alpha(dark ? "#22D3EE" : "#C4B5FD", dark ? 0.07 : 0.12)}, transparent 60%)`,
              `linear-gradient(${grid} 1px, transparent 1px)`,
              `linear-gradient(90deg, ${grid} 1px, transparent 1px)`,
            ].join(", "),
            backgroundSize: "auto, auto, 32px 32px, 32px 32px",
          },
        },
      },
      MuiPaper: {
        styleOverrides: {
          root: { backgroundImage: "none" },
          outlined: ({ theme: t }) => ({
            borderColor: t.palette.divider,
            borderRadius: 12,
            transition: "border-color 200ms, box-shadow 200ms",
            "&:hover": {
              borderColor: alpha(t.palette.secondary.main, 0.5),
            },
          }),
        },
      },
      MuiButton: {
        defaultProps: { disableElevation: true },
        styleOverrides: {
          root: { borderRadius: 999, paddingInline: 18, transition: "all 180ms" },
          outlined: ({ theme: t }) => ({
            borderColor: t.palette.divider,
            color: t.palette.text.primary,
            "&:hover": {
              borderColor: t.palette.secondary.main,
              backgroundColor: alpha(t.palette.secondary.main, 0.08),
            },
          }),
        },
      },
      MuiOutlinedInput: {
        styleOverrides: {
          root: ({ theme: t }) => ({
            borderRadius: 16,
            backgroundColor: alpha(t.palette.background.paper, dark ? 0.7 : 0.85),
            backdropFilter: "blur(8px)",
            "& .MuiOutlinedInput-notchedOutline": {
              borderColor: t.palette.divider,
            },
            "&:hover .MuiOutlinedInput-notchedOutline": {
              borderColor: t.palette.text.secondary,
            },
            "&.Mui-focused .MuiOutlinedInput-notchedOutline": {
              borderColor: t.palette.secondary.main,
              borderWidth: 1,
            },
            "&.Mui-focused": {
              boxShadow: `0 0 0 3px ${alpha(t.palette.secondary.main, 0.18)}`,
            },
          }),
        },
      },
      MuiChip: { styleOverrides: { root: { fontWeight: 500 } } },
      MuiAlert: { styleOverrides: { root: { borderRadius: 12 } } },
      // Neural Lab: the active stage glows and finished stages connect with a gradient.
      MuiStepIcon: {
        styleOverrides: {
          root: ({ theme: t }) => ({
            "&.Mui-active": {
              filter: `drop-shadow(0 0 6px ${alpha(t.palette.glow, 0.8)})`,
              animation: "rp-pulse 1.8s ease-in-out infinite",
            },
            "@keyframes rp-pulse": {
              "0%, 100%": { opacity: 1 },
              "50%": { opacity: 0.65 },
            },
            "@media (prefers-reduced-motion: reduce)": {
              "&.Mui-active": { animation: "none" },
            },
          }),
        },
      },
      MuiStepConnector: {
        styleOverrides: {
          line: ({ theme: t }) => ({ borderColor: t.palette.divider, borderTopWidth: 2 }),
        },
      },
      MuiTabs: {
        styleOverrides: {
          indicator: ({ theme: t }) => ({
            backgroundColor: t.palette.secondary.main,
          }),
        },
      },
      MuiTab: {
        styleOverrides: {
          root: ({ theme: t }) => ({
            borderRadius: 10,
            "&.Mui-selected": {
              color: t.palette.text.primary,
              backgroundColor: alpha(t.palette.secondary.main, 0.1),
            },
          }),
        },
      },
      MuiLink: {
        defaultProps: { underline: "hover" },
        styleOverrides: { root: { color: "inherit" } },
      },
    },
  });
}

/** The light theme, for tests and as a default. */
export const theme = makeTheme("light");

declare module "@mui/material/styles" {
  interface Palette {
    sidebar: string;
    bubble: string;
    glow: string;
  }
  interface PaletteOptions {
    sidebar?: string;
    bubble?: string;
    glow?: string;
  }
}
