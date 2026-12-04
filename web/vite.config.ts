import { defineConfig } from "vite";
import react from "@vitejs/plugin-react";

declare const process: { env: Record<string, string | undefined> };

export default defineConfig({
  plugins: [react()],
  server: { port: 5173, proxy: { "/api": process.env.API_URL ?? "http://localhost:8000" } },
  build: {
    rollupOptions: {
      // the app at /, the marketing page at /landing/
      input: { main: "index.html", landing: "landing/index.html" },
    },
  },
});
