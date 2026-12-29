import { existsSync, readdirSync } from "node:fs";
import { homedir } from "node:os";
import { join } from "node:path";
import { chromium } from "@playwright/test";

export interface ResolveChromiumOptions {
  env?: NodeJS.ProcessEnv;
  cacheDir?: string;
  bundledExecutablePath?: () => string | undefined;
  systemPaths?: readonly string[];
  exists?: (path: string) => boolean;
  readdir?: (path: string) => string[];
}

const DEFAULT_SYSTEM_PATHS = [
  "/usr/bin/google-chrome",
  "/usr/bin/chromium",
  "/usr/bin/chromium-browser",
] as const;

const CHROMIUM_DIR_RE = /^chromium-(\d+)$/;

export function parseChromiumRevision(dirName: string): number | null {
  const match = CHROMIUM_DIR_RE.exec(dirName);
  if (!match) {
    return null;
  }
  const revision = Number(match[1]);
  return Number.isSafeInteger(revision) ? revision : null;
}

export function sortChromiumDirs(entries: readonly string[]): string[] {
  return entries
    .filter((name) => name.startsWith("chromium-"))
    .sort((a, b) => {
      const revA = parseChromiumRevision(a);
      const revB = parseChromiumRevision(b);
      if (revA !== null && revB !== null) {
        if (revB !== revA) {
          return revB - revA;
        }
        return a < b ? 1 : a > b ? -1 : 0;
      }
      if (revA !== null) return -1;
      if (revB !== null) return 1;
      return a < b ? 1 : a > b ? -1 : 0;
    });
}

export function resolveChromiumExecutable(options: ResolveChromiumOptions = {}): string | undefined {
  const env = options.env ?? process.env;
  const exists = options.exists ?? existsSync;
  const readdir = options.readdir ?? ((dir: string) => readdirSync(dir));

  const override = env.CHROMIUM;
  if (override !== undefined && override.length > 0) {
    if (!exists(override)) {
      throw new Error(
        `CHROMIUM environment variable points to a nonexistent path: ${JSON.stringify(override)}`,
      );
    }
    return override;
  }

  const bundled = (options.bundledExecutablePath ?? (() => chromium.executablePath()))();
  if (bundled && exists(bundled)) {
    return undefined;
  }

  const cacheDir = options.cacheDir ?? join(homedir(), ".cache", "ms-playwright");
  if (exists(cacheDir)) {
    const dirs = sortChromiumDirs(readdir(cacheDir));
    for (const dir of dirs) {
      for (const rel of ["chrome-linux64/chrome", "chrome-linux/chrome"]) {
        const candidate = join(cacheDir, dir, rel);
        if (exists(candidate)) return candidate;
      }
    }
  }

  const systemPaths = options.systemPaths ?? DEFAULT_SYSTEM_PATHS;
  for (const sysPath of systemPaths) {
    if (exists(sysPath)) return sysPath;
  }
  return undefined;
}
