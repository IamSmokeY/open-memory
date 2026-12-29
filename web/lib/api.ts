// What the Python server returns, and the calls to it.

export type Source = { id: string; label: string; type: string; created_by: string; created_at: string; n?: number };
export type Ref = { id: string; label: string; type?: string };
export type Entry = {
  subject: Ref | null;
  name: string;
  tag: string;
  text: string;
  first_at: string;
  last_at: string;
  sources: Source[];
};
export type Brief = { summary: string; entries: Entry[]; memories: number; written_at: string; kept: boolean };
export type Plan = { id: string; label: string; due: string; overdue: boolean; about: Ref[] };
export type Project = {
  id: string;
  label: string;
  memories: number;
  last_at: string;
  bars: number[];
  stands: string | null;
  open: string | null;
  latest: string | null;
};
export type Home = {
  today: string;
  periods: { key: string; memories: number; from: string }[];
  track: Plan[];
  projects: Project[];
  available: boolean;
};
export type Subject = {
  id: string;
  label: string;
  type: string;
  summary: string | null;
  memories: number;
  last_at: string | null;
  bars: number[];
  saved_by: { app: string; memories: number }[];
  people: Ref[];
  connected: Ref[];
  recent: Source[];
};
export type Report = {
  stands: string;
  open: { text: string }[];
  decided: { text: string; date: string; why: string }[];
  timeline: { text: string; date: string }[];
  memories: number;
  written_at: string;
  kept: boolean;
};
export type Show =
  | { kind: "chart"; title: string; style: "bar" | "line"; unit: string; points: { label: string; value: number }[] }
  | { kind: "choices"; title: string; options: string[]; answer: number | null }
  | { kind: "image"; title: string; url: string }
  | { kind: "links"; title: string; items: { title: string; url: string }[] };
export type Change = { kind: string; label: string; id: string; to?: string; before?: string | null };
export type AgentEvent =
  | { type: "step"; text: string; subject?: string | null; fresh?: boolean; stage?: number }
  | { type: "stages"; titles: string[] }
  | { type: "found"; memories: { id: string; label: string }[] }
  | { type: "text"; text: string }
  | { type: "reset" }
  | { type: "show"; block: Show }
  | { type: "change"; change: Change }
  | { type: "error"; text: string }
  | { type: "undone"; at: number }
  | { type: "done"; answer: string; sources: Source[]; followups: string[]; read: number; changes: Change[] };

export const TZ = typeof Intl === "undefined" ? "UTC" : Intl.DateTimeFormat().resolvedOptions().timeZone || "UTC";

/** A session that ended sends the whole app back to sign-in. */
function signedOut(res: Response) {
  if (res.status !== 401) return;
  location.reload();
  throw new Error("Sign in again to carry on.");
}

export async function api<T>(path: string, body?: unknown): Promise<T> {
  const res = await fetch(path, {
    method: body ? "POST" : "GET",
    headers: body ? { "Content-Type": "application/json" } : undefined,
    body: body ? JSON.stringify(body) : undefined,
  });
  signedOut(res);
  const data = await res.json().catch(() => ({}));
  if (!res.ok) throw Object.assign(new Error(data.detail || data.error || "That didn't work. Try again."), { status: res.status });
  return data as T;
}

/** What the person said, answered as it is written. The reply runs on the server and is read in short
 * requests, so it survives a dropped connection and a host that cuts long requests off. */
export async function converse(
  body: { question: string; subject?: string | null; focus?: string | null; history: { q: string; a: string }[]; images?: { media_type: string; data: string }[] },
  on: (event: AgentEvent) => void,
) {
  await follow(started(await api<{ id?: string }>("/api/ask/start", { ...body, tz: TZ })), on);
}

/** Whether a dream is running on the server, or ended within the hour, and which run it is. */
export const dreamState = () => api<{ id: string | null; running: boolean }>("/api/dream");

/** Follow the dream the server is running, from its start: it does not belong to the page that asked for it. */
export async function followDream(on: (event: AgentEvent) => void) {
  await follow(started(await api<{ id?: string }>("/api/dream/join", {})), on);
}

function started(out: { id?: string }) {
  if (!out.id) throw new Error("That didn't start properly. Check what changed before trying again.");
  return out.id;
}

async function follow(id: string, on: (event: AgentEvent) => void) {
  let after = 0;
  let misses = 0;
  let ended = false;
  for (;;) {
    let res: Response;
    try {
      res = await fetch(`/api/run/${encodeURIComponent(id)}?after=${after}`, { cache: "no-store" });
    } catch {
      // The line dropped, not the reply: it is still running on the server, so ask again shortly.
      if (++misses > 8) throw new Error("The connection was lost. What was changed so far is kept.");
      await new Promise((r) => setTimeout(r, 1000 * Math.min(misses, 4)));
      continue;
    }
    signedOut(res);
    if (res.status === 404) throw new Error("The reply was cut off because the server restarted. What it changed so far is kept.");
    if (!res.ok) {
      if (++misses > 8) throw new Error("That couldn't be answered just now.");
      await new Promise((r) => setTimeout(r, 1000 * Math.min(misses, 4)));
      continue;
    }
    // The line can also drop part way through the answer to one request: nothing was taken from it, so ask again.
    const out = (await res.json().catch(() => null)) as { events: AgentEvent[]; next: number; done: boolean } | null;
    if (!out) {
      if (++misses > 8) throw new Error("The connection was lost. What was changed so far is kept.");
      continue;
    }
    misses = 0;
    after = out.next;
    for (const event of out.events) {
      if (event.type === "done" || event.type === "error") ended = true;
      on(event);
    }
    if (out.done) break;
  }
  // A reply that stops without its last event was cut off on the way, not finished.
  if (!ended) throw new Error("The reply was cut off before it finished. What it changed so far is kept.");
}
