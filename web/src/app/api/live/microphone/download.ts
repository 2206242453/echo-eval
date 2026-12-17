import { readFile } from "node:fs/promises";
import path from "node:path";

function microphoneEndpoint(request: Request, publicOrigin?: string) {
  // Next's custom HTTP server may use its bind address in request.url.
  // Never copy the page URL, credentials or query parameters into the file.
  const url = new URL(publicOrigin || request.url);
  if (url.protocol !== "http:" && url.protocol !== "https:") throw new Error("Invalid origin");
  const host = (!publicOrigin && request.headers.get("host")) || url.host;
  if (!/^(?:[a-z0-9.-]+|\[[a-f\d:.]+\])(?::\d{1,5})?$/i.test(host)) throw new Error("Invalid host");
  return new URL(`${url.protocol === "https:" ? "wss" : "ws"}://${host}/ws/live-mic`).href;
}

export async function microphoneDownload(request: Request, publicOrigin?: string) {
  const headers = { "Cache-Control": "private, no-store" };
  let endpoint: string;
  try {
    endpoint = microphoneEndpoint(request, publicOrigin);
  } catch {
    return new Response("云端地址无效，请检查 ECHO_EVAL_PUBLIC_ORIGIN 设置。", { status: 400, headers });
  }
  const [template, capture, talk] = await Promise.all([
    readFile(path.join(process.cwd(), "src/app/api/live/microphone/microphone.html"), "utf8"),
    readFile(path.join(process.cwd(), "public/live-microphone.js"), "utf8"),
    readFile(path.join(process.cwd(), "public/live-talk.js"), "utf8"),
  ]);
  const html = template.replaceAll("{{ENDPOINT}}", endpoint)
    .replace("{{SCRIPTS}}", () => [capture, talk].map((source) =>
      `<script>${source.replace(/<\/script/gi, "<\\/script")}</script>`
    ).join("\n"));
  return new Response(html, {
    headers: {
      ...headers,
      "Content-Disposition": 'attachment; filename="echo-live-microphone.html"',
      "Content-Type": "text/html; charset=utf-8",
      "X-Content-Type-Options": "nosniff",
    },
  });
}
