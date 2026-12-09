/// <reference types="vitest/config" />
import { defineConfig } from "vite";
import react from "@vitejs/plugin-react";

export default defineConfig({
  plugins: [react()],
  server: {
    proxy: {
      "/api": "http://localhost:8100",
      "/g": "http://localhost:8100",
    },
  },
  build: { outDir: "../autominds/static", emptyOutDir: true },
  test: { globals: true, environment: "jsdom", setupFiles: ["./src/setupTests.ts"] },
});
