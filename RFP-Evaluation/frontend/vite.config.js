import { defineConfig } from "vite";
import react from "@vitejs/plugin-react";

export default defineConfig({
  plugins: [react()],
  base: "/stage1/",
  server: {
    // 8000 is the backend (python -m app); the dev server proxies /api to it
    port: 5173,
    proxy: {
      "/api": "http://127.0.0.1:8000",
    },
  },
});
