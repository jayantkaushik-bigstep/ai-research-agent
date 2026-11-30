import react from "@vitejs/plugin-react";
import { defineConfig } from "vitest/config";

// Where the dev server sends /api. The Docker Compose stack sets http://api:8000.
const apiProxyTarget = process.env.API_PROXY_TARGET || "http://localhost:8000";

export default defineConfig({
  plugins: [react()],
  server: {
    // ALLOWED_ORIGIN defaults to http://localhost:5173, so the port must not drift.
    port: 5173,
    strictPort: true,
    // The API has no CORS by design: the browser talks to one origin, as it does behind Caddy.
    // The Origin header is passed through unchanged for the backend's origin check.
    proxy: {
      "/api": apiProxyTarget,
    },
    // File events don't cross every Docker bind mount (Colima, some VMs); compose polls instead.
    watch: { usePolling: process.env.WATCH_POLLING === "true" },
  },
  test: {
    environment: "jsdom",
    setupFiles: ["./src/test/setup.ts"],
  },
});
