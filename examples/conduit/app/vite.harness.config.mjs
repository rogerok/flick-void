import { resolve } from "node:path";
import { flickVite } from "@flick-lang/astro/vite";
import { defineConfig } from "vite";

const api = `http://127.0.0.1:${process.env.API_PORT ?? "8000"}`;

export default defineConfig({
  plugins: [flickVite()],
  build: {
    outDir: "dist-harness",
    emptyOutDir: true,
    rollupOptions: {
      input: resolve(import.meta.dirname, "submit-harness.html"),
    },
  },
  server: {
    proxy: { "/api": api },
  },
});
