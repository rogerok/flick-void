import { mkdirSync, mkdtempSync, rmSync, writeFileSync } from "node:fs";
import { tmpdir } from "node:os";
import { join } from "node:path";
import { expect, test } from "@playwright/test";

import {
  parseChromiumRevision,
  resolveChromiumExecutable,
  sortChromiumDirs,
} from "../resolve-chromium";

function createFakeChrome(cacheDir: string, dirName: string, rel = "chrome-linux64/chrome"): string {
  const fullPath = join(cacheDir, dirName, rel);
  mkdirSync(join(cacheDir, dirName, rel.split("/")[0]), { recursive: true });
  writeFileSync(fullPath, "");
  return fullPath;
}

test.describe("resolve-chromium (#315)", () => {
  test("parseChromiumRevision parses strictly numeric chromium-<rev> names and rejects non-numeric suffixes", () => {
    expect(parseChromiumRevision("chromium-1208")).toBe(1208);
    expect(parseChromiumRevision("chromium-999")).toBe(999);
    expect(parseChromiumRevision("chromium-0")).toBe(0);
    expect(parseChromiumRevision("chromium-")).toBeNull();
    expect(parseChromiumRevision("chromium-tip-of-tree-1234")).toBeNull();
    expect(parseChromiumRevision("chromium-1208-beta")).toBeNull();
    expect(parseChromiumRevision("chromium-1e5")).toBeNull();
    expect(parseChromiumRevision("chromium_headless_shell-1208")).toBeNull();
    expect(parseChromiumRevision("firefox-1532")).toBeNull();
  });

  test("sortChromiumDirs orders numeric revisions descending ahead of non-numeric suffixes", () => {
    const input = [
      "firefox-1532",
      "chromium_headless_shell-1208",
      "chromium-999",
      "chromium-tip-of-tree-1234",
      "chromium-1208",
      "chromium-10000",
      "chromium-abc",
      "chromium-1208-beta",
      "chromium-42",
    ];
    const snapshot = [...input];

    expect(sortChromiumDirs(input)).toEqual([
      "chromium-10000",
      "chromium-1208",
      "chromium-999",
      "chromium-42",
      "chromium-tip-of-tree-1234",
      "chromium-abc",
      "chromium-1208-beta",
    ]);
    // Must not mutate caller's array.
    expect(input).toEqual(snapshot);
  });

  test("selects chromium-1208 over chromium-999 and non-numeric chromium-* cache dirs", () => {
    const tempRoot = mkdtempSync(join(tmpdir(), "void-resolve-chromium-"));
    try {
      const cacheDir = join(tempRoot, "ms-playwright");
      createFakeChrome(cacheDir, "chromium-999");
      const expected = createFakeChrome(cacheDir, "chromium-1208");
      createFakeChrome(cacheDir, "chromium-tip-of-tree-9999");

      const resolved = resolveChromiumExecutable({
        env: {},
        cacheDir,
        bundledExecutablePath: () => join(tempRoot, "missing-bundled-chrome"),
        systemPaths: [],
      });
      expect(resolved).toBe(expected);
    } finally {
      rmSync(tempRoot, { recursive: true, force: true });
    }
  });

  test("falls back to next highest numeric revision when top revision dir lacks binary", () => {
    const tempRoot = mkdtempSync(join(tmpdir(), "void-resolve-chromium-"));
    try {
      const cacheDir = join(tempRoot, "ms-playwright");
      mkdirSync(join(cacheDir, "chromium-1300"), { recursive: true });
      const expected = createFakeChrome(cacheDir, "chromium-1208", "chrome-linux/chrome");
      createFakeChrome(cacheDir, "chromium-999");

      const resolved = resolveChromiumExecutable({
        env: {},
        cacheDir,
        bundledExecutablePath: () => undefined,
        systemPaths: [],
      });
      expect(resolved).toBe(expected);
    } finally {
      rmSync(tempRoot, { recursive: true, force: true });
    }
  });

  test("throws loudly when CHROMIUM env override points to a nonexistent path", () => {
    const tempRoot = mkdtempSync(join(tmpdir(), "void-resolve-chromium-"));
    try {
      const existingBundled = join(tempRoot, "existing-bundled-chrome");
      writeFileSync(existingBundled, "");
      const missingPath = join(tempRoot, "does-not-exist", "chrome");

      expect(() =>
        resolveChromiumExecutable({
          env: { CHROMIUM: missingPath },
          bundledExecutablePath: () => existingBundled,
          systemPaths: [],
        }),
      ).toThrow(/CHROMIUM.*nonexistent path/);
    } finally {
      rmSync(tempRoot, { recursive: true, force: true });
    }
  });

  test("uses explicit existing CHROMIUM override and ignores empty CHROMIUM env", () => {
    const tempRoot = mkdtempSync(join(tmpdir(), "void-resolve-chromium-"));
    try {
      const explicitChrome = join(tempRoot, "custom-chrome");
      writeFileSync(explicitChrome, "");
      const cacheDir = join(tempRoot, "ms-playwright");
      const cachedChrome = createFakeChrome(cacheDir, "chromium-1208");

      expect(
        resolveChromiumExecutable({
          env: { CHROMIUM: explicitChrome },
          cacheDir,
          bundledExecutablePath: () => undefined,
          systemPaths: [],
        }),
      ).toBe(explicitChrome);

      expect(
        resolveChromiumExecutable({
          env: { CHROMIUM: "" },
          cacheDir,
          bundledExecutablePath: () => undefined,
          systemPaths: [],
        }),
      ).toBe(cachedChrome);
    } finally {
      rmSync(tempRoot, { recursive: true, force: true });
    }
  });

  test("returns undefined when bundled Chromium exists, falls back to systemPaths, and returns undefined if none exist", () => {
    const tempRoot = mkdtempSync(join(tmpdir(), "void-resolve-chromium-"));
    try {
      const bundledChrome = join(tempRoot, "bundled-chrome");
      const systemChrome = join(tempRoot, "system-chrome");
      writeFileSync(bundledChrome, "");
      writeFileSync(systemChrome, "");
      const missingCacheDir = join(tempRoot, "no-ms-playwright");

      expect(
        resolveChromiumExecutable({
          env: {},
          cacheDir: missingCacheDir,
          bundledExecutablePath: () => bundledChrome,
          systemPaths: [systemChrome],
        }),
      ).toBeUndefined();

      expect(
        resolveChromiumExecutable({
          env: {},
          cacheDir: missingCacheDir,
          bundledExecutablePath: () => join(tempRoot, "missing-bundled"),
          systemPaths: [join(tempRoot, "missing-system"), systemChrome],
        }),
      ).toBe(systemChrome);

      expect(
        resolveChromiumExecutable({
          env: {},
          cacheDir: missingCacheDir,
          bundledExecutablePath: () => undefined,
          systemPaths: [join(tempRoot, "missing-system")],
        }),
      ).toBeUndefined();
    } finally {
      rmSync(tempRoot, { recursive: true, force: true });
    }
  });
});
