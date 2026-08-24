/** @type {import('next').NextConfig} */
// Same-origin backend: the UI, the map bundle, and the API are all served from one
// origin. In dev these rewrites proxy the API paths to the FastAPI backend; in prod
// nginx fronts `next start` the same way. Set BACKEND_INTERNAL_URL if the backend
// isn't on localhost:8000.
const BACKEND = process.env.BACKEND_INTERNAL_URL || "http://localhost:8000";
const API_PATHS = [
  "/reveal-data", "/ask", "/chat", "/chat/stream", "/chat/reset", "/chat/list", "/report",
  "/topology", "/topology/l7", "/topology/aws", "/firing", "/graph", "/architecture", "/packing",
];

const nextConfig = {
  reactStrictMode: true,
  // Next's gzip compression buffers streaming responses, which holds the /chat/stream
  // SSE events until the run ends — the live feed then shows nothing until the answer.
  // nginx handles compression in prod anyway.
  compress: false,
  // Agent runs regularly exceed the dev proxy's 30s default, which surfaces in the
  // UI as a bogus "check your ANTHROPIC_API_KEY" error. Prod (nginx) is unaffected.
  experimental: { proxyTimeout: 600_000 },
  async rewrites() {
    return [
      ...API_PATHS.map((p) => ({ source: p, destination: `${BACKEND}${p}` })),
      { source: "/chat/history/:path*", destination: `${BACKEND}/chat/history/:path*` },
      { source: "/health/:path*", destination: `${BACKEND}/health/:path*` },
      { source: "/reports/:path*", destination: `${BACKEND}/reports/:path*` },
    ];
  },
};
export default nextConfig;
