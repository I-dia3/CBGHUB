import react from "@vitejs/plugin-react";
import { defineConfig } from "vite";

// Served by nginx at admin.<base domain>/ ; API is same-origin /admin/v1/*.
export default defineConfig({
  base: "/",
  plugins: [react()],
  build: { outDir: "dist", sourcemap: false },
});
