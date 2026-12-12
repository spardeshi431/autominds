/// <reference types="vitest/config" />
import { defineConfig } from "vite";
import react from "@vitejs/plugin-react";

// shims Node 22 APIs jsdom needs when the tests run on Node 20 (a no-op on newer Node)
const node20Polyfill = decodeURIComponent(new URL("./node20-polyfill.cjs", import.meta.url).pathname);

export default defineConfig({
  plugins: [react()],
  server: {
    proxy: {
      "/api": "http://localhost:8100",
      "/g": "http://localhost:8100",
    },
  },
  build: { outDir: "../autominds/static", emptyOutDir: true },
  test: { globals: true, environment: "jsdom", setupFiles: ["./src/setupTests.ts"],
          execArgv: ["--require", node20Polyfill] },
});
