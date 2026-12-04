import { defineConfig } from "vite";
import react from "@vitejs/plugin-react";

export default defineConfig({
  plugins: [react()],
  server: {
    port: 5173,
    fs: {
      allow: [".."],
    },
    proxy: {
      "/api": "http://localhost:8000",
      "/livez": "http://localhost:8000",
      "/readyz": "http://localhost:8000",
    },
  },
});
