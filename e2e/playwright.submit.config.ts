import { defineConfig, devices } from "@playwright/test";

import { resolveChromiumExecutable } from "./resolve-chromium";

const executablePath = resolveChromiumExecutable();

export default defineConfig({
  testDir: "./submit",
  fullyParallel: false,
  forbidOnly: !!process.env.CI,
  retries: 0,
  workers: 1,
  reporter: "list",
  timeout: 20_000,
  use: {
    baseURL: process.env.BASE_URL ?? "http://127.0.0.1:8039",
    trace: "retain-on-failure",
    screenshot: "only-on-failure",
    actionTimeout: 5_000,
    navigationTimeout: 10_000,
    launchOptions: executablePath ? { executablePath } : {},
  },
  expect: {
    timeout: 5_000,
  },
  projects: [
    {
      name: "chromium",
      use: { ...devices["Desktop Chrome"] },
    },
  ],
});
