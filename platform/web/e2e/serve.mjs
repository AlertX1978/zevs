// Minimal static server for the Next.js export: /x -> x.html or x/index.html (like nginx try_files).
import { createServer } from "node:http";
import { readFile, stat } from "node:fs/promises";
import { extname, join, normalize, resolve } from "node:path";

const root = resolve(process.env.OUT_DIR ?? new URL("./.out", import.meta.url).pathname);
const types = {
  ".html": "text/html; charset=utf-8",
  ".js": "text/javascript; charset=utf-8",
  ".css": "text/css; charset=utf-8",
  ".json": "application/json",
  ".svg": "image/svg+xml",
  ".woff2": "font/woff2",
  ".woff": "font/woff",
  ".txt": "text/plain; charset=utf-8",
  ".ico": "image/x-icon",
};

async function find(path) {
  for (const p of [path, `${path}.html`, join(path, "index.html")]) {
    try {
      if ((await stat(p)).isFile()) return p;
    } catch {
      /* next candidate */
    }
  }
  return null;
}

createServer(async (req, res) => {
  const url = new URL(req.url ?? "/", "http://x");
  if (url.pathname === "/healthz") {
    res.writeHead(200, { "Content-Type": "text/plain" }).end("ok\n");
    return;
  }
  const path = normalize(join(root, decodeURIComponent(url.pathname)));
  const file = path.startsWith(root) ? await find(path) : null;
  if (!file) {
    res.writeHead(404, { "Content-Type": "text/plain" }).end("not found\n");
    return;
  }
  res.writeHead(200, { "Content-Type": types[extname(file)] ?? "application/octet-stream", "Cache-Control": "no-store" });
  res.end(await readFile(file));
}).listen(4173, "127.0.0.1");
