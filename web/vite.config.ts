import react from "@vitejs/plugin-react";
import { defineConfig } from "vitest/config";

export default defineConfig({
  plugins: [react()],
  server: {
    // ALLOWED_ORIGIN defaults to http://localhost:5173, so the port must not drift.
    port: 5173,
    strictPort: true,
    // The API has no CORS by design: the browser talks to one origin, as it does behind Caddy.
    // The Origin header is passed through unchanged for the backend's origin check.
    proxy: {
      "/api": "http://localhost:8000",
    },
  },
  test: {
    environment: "jsdom",
    setupFiles: ["./src/test/setup.ts"],
  },
});
