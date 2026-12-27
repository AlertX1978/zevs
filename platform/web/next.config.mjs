/** @type {import('next').NextConfig} */
const nextConfig = {
  // Static export: `next build` writes plain files to ./out, served by nginx (no Node at runtime).
  output: "export",
  reactStrictMode: true,
  images: { unoptimized: true },
  poweredByHeader: false,
  // client routes: /builder, /backtest, ... are pre-rendered shells; ids travel in the query string
  trailingSlash: false,
};

export default nextConfig;
