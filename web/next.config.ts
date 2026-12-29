import type { NextConfig } from "next";

// Production is plain files: `next build` writes them to out/, and the host serves them beside the
// Python server's /api. In development this app runs its own server and passes /api on itself
// (app/api/[...path]/route.dev.ts), which the built files leave out.
const dev = process.env.NODE_ENV !== "production";

const nextConfig: NextConfig = {
  output: dev ? undefined : "export",
  pageExtensions: dev ? ["dev.ts", "tsx", "ts"] : ["tsx", "ts"],
  devIndicators: false,
  allowedDevOrigins: (process.env.OPEN_MEMORY_DEV_ORIGINS || "").split(",").filter(Boolean),
};

export default nextConfig;
