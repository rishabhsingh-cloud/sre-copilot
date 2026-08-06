/** @type {import('next').NextConfig} */
// Same-origin backend: the UI, the map bundle, and the API are all served from one
// origin. In dev these rewrites proxy the API paths to the FastAPI backend; in prod
// nginx fronts `next start` the same way. Set BACKEND_INTERNAL_URL if the backend
// isn't on localhost:8000.
const BACKEND = process.env.BACKEND_INTERNAL_URL || "http://localhost:8000";
const API_PATHS = [
  "/reveal-data", "/ask", "/chat", "/chat/reset", "/chat/list",
  "/topology", "/topology/l7", "/topology/aws", "/firing", "/graph", "/architecture", "/packing",
];

const nextConfig = {
  reactStrictMode: true,
  async rewrites() {
    return [
      ...API_PATHS.map((p) => ({ source: p, destination: `${BACKEND}${p}` })),
      { source: "/chat/history/:path*", destination: `${BACKEND}/chat/history/:path*` },
      { source: "/health/:path*", destination: `${BACKEND}/health/:path*` },
    ];
  },
};
export default nextConfig;
