import react from "@vitejs/plugin-react";
import { defineConfig } from "vite";

// Served by nginx at <base domain>/auth/ (spec §1.1).
export default defineConfig({
  base: "/auth/",
  plugins: [react()],
  build: { outDir: "dist", sourcemap: false },
});
