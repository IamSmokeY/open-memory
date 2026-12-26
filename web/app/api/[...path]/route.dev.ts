// In development the data and the AI live in the Python server; this passes /api to it.
// It keeps that server's own rule: changes may only come from this site's own pages.

const API = process.env.OPEN_MEMORY_API || "http://127.0.0.1:8766";
const WRITES = new Set(["POST", "PUT", "PATCH", "DELETE"]);

async function pass(request: Request) {
  const url = new URL(request.url);
  const host = request.headers.get("host") || url.host;
  if (WRITES.has(request.method)) {
    const site = request.headers.get("sec-fetch-site");
    const origin = request.headers.get("origin");
    let mine = true;
    if (origin) {
      try {
        mine = new URL(origin).host === host;
      } catch {
        mine = false; // "null" or anything that is not an address
      }
    }
    if ((site && site !== "same-origin" && site !== "none") || !mine) {
      return Response.json({ error: "Requests must come from this site." }, { status: 403 });
    }
  }
  const headers = new Headers();
  for (const name of ["content-type", "accept", "cookie"]) {
    const value = request.headers.get(name);
    if (value) headers.set(name, value);
  }
  const upstream = await fetch(`${API}${url.pathname}${url.search}`, {
    method: request.method,
    headers,
    body: WRITES.has(request.method) ? await request.text() : undefined,
    cache: "no-store",
  }).catch(() => null);
  if (!upstream) return Response.json({ error: "The memory server isn't reachable." }, { status: 502 });
  // Streamed replies are marked "no-transform" so they are passed on as they arrive, not held back to be compressed.
  const streamed = (upstream.headers.get("content-type") || "").includes("text/event-stream");
  const out = new Headers({ "Cache-Control": streamed ? "no-store, no-transform" : "no-store" });
  for (const name of ["content-type", "set-cookie", "x-accel-buffering"]) {
    const value = upstream.headers.get(name);
    if (value) out.set(name, value);
  }
  return new Response(upstream.body, { status: upstream.status, headers: out });
}

export const dynamic = "force-dynamic";
export { pass as GET, pass as POST, pass as PUT, pass as PATCH, pass as DELETE };
