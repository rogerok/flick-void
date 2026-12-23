import { defineConfig } from "@playwright/test";

import { resolveChromiumExecutable } from "./resolve-chromium";
import { baseConfig } from "./vendor/realworld/specs/e2e/playwright.base";

process.env.TEST_MODE ??= "fullstack";
const executablePath = resolveChromiumExecutable();

export default defineConfig({
  ...baseConfig,
  testDir: "./vendor/realworld/specs/e2e",
  reporter: "list",
  use: {
    ...baseConfig.use,
    baseURL: process.env.BASE_URL ?? "http://127.0.0.1:8038",
    launchOptions: executablePath ? { executablePath } : {},
  },
});
