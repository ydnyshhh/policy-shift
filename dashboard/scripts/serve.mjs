import { createReadStream, statSync } from "node:fs";
import { createServer } from "node:http";
import { extname, join, relative, resolve, sep } from "node:path";

const root = resolve("out");
const base = process.env.NEXT_PUBLIC_BASE_PATH ?? "";
const port = Number(process.argv[2] ?? 4173);
const types = {
  ".html": "text/html; charset=utf-8", ".css": "text/css; charset=utf-8",
  ".js": "text/javascript; charset=utf-8", ".json": "application/json",
  ".jsonl": "application/x-ndjson", ".zip": "application/zip", ".txt": "text/plain; charset=utf-8",
};

createServer((request, response) => {
  try {
    const url = decodeURIComponent(new URL(request.url ?? "/", "http://127.0.0.1").pathname);
    if (base && !url.startsWith(`${base}/`)) throw new Error("Outside the export prefix.");
    const rest = url.slice(base.length);
    if (!/^\/[a-zA-Z0-9_\-./()[\]]*$/.test(rest) || rest.split("/").includes("..")) throw new Error("Invalid static path.");
    let file = resolve(root, `.${rest}`);
    if (relative(root, file).startsWith(`..${sep}`) || relative(root, file) === "..") throw new Error("Outside the export.");
    if (statSync(file).isDirectory()) file = join(file, "index.html");
    if (!statSync(file).isFile()) throw new Error("Missing static file.");
    response.setHeader("Content-Type", types[extname(file)] ?? "application/octet-stream");
    if (request.method === "HEAD") response.end();
    else createReadStream(file).pipe(response);
  } catch {
    response.statusCode = 404;
    response.setHeader("Content-Type", "text/html; charset=utf-8");
    createReadStream(join(root, "404.html")).on("error", () => response.end("Page unavailable")).pipe(response);
  }
}).listen(port, "127.0.0.1", () => console.log(`Local: http://127.0.0.1:${port}${base}/`));
