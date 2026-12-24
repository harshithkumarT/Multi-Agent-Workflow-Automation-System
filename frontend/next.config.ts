import type { NextConfig } from "next";

// Where the FastAPI service listens. Read when the server starts (and baked in by
// `next build`), so the browser only ever talks to this origin.
const apiUrl = (process.env.API_URL ?? "http://localhost:8000").replace(/\/+$/, "");

const nextConfig: NextConfig = {
  // .next/standalone: a minimal server.js and only the files it needs (frontend/Dockerfile).
  output: "standalone",
  // Also baked in for proxy.ts, which asks the API whether a session is still good.
  env: { API_URL: apiUrl },
  experimental: {
    agentFeedback: true,
  },
  cacheComponents: true,
  partialPrefetching: true,
  turbopack: {
    rules: {
      "*.css": {
        loaders: ["@tailwindcss/turbopack"],
        as: "*.css",
      },
    },
  },
  async headers() {
    // The reset token is in this URL until the page removes it. The header also covers
    // the requests the browser makes before it reads the page's referrer meta tag.
    return [
      {
        source: "/reset-password",
        headers: [{ key: "Referrer-Policy", value: "no-referrer" }],
      },
    ];
  },
  async rewrites() {
    // Same-origin proxy: the API's httpOnly cookie stays first-party.
    return [{ source: "/api/:path*", destination: `${apiUrl}/:path*` }];
  },
};

export default nextConfig;
