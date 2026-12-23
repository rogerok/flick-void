import { existsSync, readdirSync } from "node:fs";
import { homedir } from "node:os";
import { join } from "node:path";
import { chromium } from "@playwright/test";

export function resolveChromiumExecutable(): string | undefined {
  if (process.env.CHROMIUM && existsSync(process.env.CHROMIUM)) {
    return process.env.CHROMIUM;
  }
  const bundled = chromium.executablePath();
  if (bundled && existsSync(bundled)) {
    return undefined;
  }
  const cacheDir = join(homedir(), ".cache", "ms-playwright");
  if (existsSync(cacheDir)) {
    const dirs = readdirSync(cacheDir)
      .filter((name) => name.startsWith("chromium-"))
      .sort()
      .reverse();
    for (const dir of dirs) {
      for (const rel of ["chrome-linux64/chrome", "chrome-linux/chrome"]) {
        const candidate = join(cacheDir, dir, rel);
        if (existsSync(candidate)) return candidate;
      }
    }
  }
  for (const sysPath of ["/usr/bin/google-chrome", "/usr/bin/chromium", "/usr/bin/chromium-browser"]) {
    if (existsSync(sysPath)) return sysPath;
  }
  return undefined;
}
