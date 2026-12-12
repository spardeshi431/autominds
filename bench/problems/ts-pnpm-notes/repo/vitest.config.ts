import { defineConfig } from "vitest/config";

export default defineConfig({
  test: {
    // every test file shares one database: run them one after another
    fileParallelism: false,
  },
});
