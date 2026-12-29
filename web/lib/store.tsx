"use client";

import { createContext, useCallback, useContext, useEffect, useMemo, useRef, useState } from "react";
import { useBack } from "./back";
import { graph } from "./graph";
import { type AgentEvent, type Brief, type Change, type Home, type Show, type Source, TZ, api, converse, dreamState, followDream } from "./api";

export const PERIODS = [
  ["since", "Since last visit"],
  ["today", "Today"],
  ["yesterday", "Yesterday"],
  ["7d", "7 days"],
  ["30d", "30 days"],
] as const;

/** Something on screen the person has picked, so "this" has a target in the conversation. */
export type Pick = { kind: "memory" | "subject"; id: string; label: string; from?: "graph" };

export type Turn = {
  id: number;
  said: string;
  about?: string;
  /** Pictures sent with it, as data URLs. */
  images?: string[];
  steps: string[];
  /** What each look through memory turned up, in the order it was found. */
  found: { id: string; label: string }[];
  /** The closest few from the latest look, shown while it works. */
  seen: { id: string; label: string }[];
  text: string;
  changes: (Change & { undone?: boolean })[];
  /** Charts, choices, pictures and links the reply put on screen. */
  shows: Show[];
  sources: Source[];
  followups: string[];
  read: number;
  busy: boolean;
  error?: string;
  /** A long run that works in named stages: which it is on, what it is doing there, and what each changed. */
  stages?: { titles: string[]; at: number; note: string; changed: number[] };
};

type BriefSlot = { loading?: boolean; error?: string; data?: Brief; fresh?: boolean; stale?: boolean };

type Store = {
  home: Home | null;
  failed: string | null;
  period: string;
  setPeriod: (key: string) => void;
  briefs: Record<string, BriefSlot>;
  loadBrief: (key: string, again?: boolean) => void;
  seen: (key: string) => void;
  refresh: () => Promise<void>;
  version: number;
  /** The panel widened for long reading. */
  reading: boolean;
  setReading: (wide: boolean) => void;
  pick: Pick | null;
  setPick: React.Dispatch<React.SetStateAction<Pick | null>>;
  turns: Turn[];
  busy: boolean;
  say: (text: string, images?: string[]) => void;
  clear: () => void;
  undo: (turn: number, change: Change) => void;
  planAction: (id: string, change: { status?: string; due?: string }) => Promise<void>;
  toast: { text: string; undo?: () => void } | null;
  dismiss: () => void;
};

const Ctx = createContext<Store | null>(null);

export function useStore() {
  const store = useContext(Ctx);
  if (!store) throw new Error("no store");
  return store;
}

/** The browser's own small store, which may be switched off or full: then nothing is kept, and nothing breaks. */
const kept = {
  get(key: string) {
    try {
      return localStorage.getItem(key);
    } catch {
      return null;
    }
  },
  set(key: string, value: string) {
    try {
      localStorage.setItem(key, value);
    } catch {}
  },
};

/** When the person was last here: kept across reloads, moved on after half an hour away. */
function lastVisit() {
  const now = Date.now();
  let seen: { last?: number; prev?: number } = {};
  try {
    const kept = JSON.parse(localStorage.getItem("om.visit") || "{}");
    if (kept && Number.isFinite(kept.last) && kept.last > 0 && kept.last <= now) seen = { last: kept.last, prev: Number.isFinite(kept.prev) && kept.prev > 0 && kept.prev <= now ? kept.prev : undefined };
  } catch {}
  if (!seen.last || now - seen.last > 30 * 60e3) seen.prev = seen.last || now - 864e5;
  seen.last = now;
  try {
    localStorage.setItem("om.visit", JSON.stringify(seen));
  } catch {}
  return new Date(seen.prev ?? now - 864e5).toISOString();
}

export function StoreProvider({ children }: { children: React.ReactNode }) {
  const [home, setHome] = useState<Home | null>(null);
  const [failed, setFailed] = useState<string | null>(null);
  const [period, setPeriod] = useState("since");
  // The wide panel is a step in the browser's history, so Back narrows it again.
  const [wide, setWide] = useBack("wide");
  const reading = wide !== null;
  const setReading = useCallback((on: boolean) => setWide(on ? "1" : null), [setWide]);
  const [briefs, setBriefs] = useState<Record<string, BriefSlot>>({});
  const [version, setVersion] = useState(0);
  const [pick, setPick] = useState<Pick | null>(null);
  const [turns, setTurns] = useState<Turn[]>([]);
  const [busy, setBusy] = useState(false);
  const [queued, setQueued] = useState<string | null>(null);
  const [toast, setToast] = useState<Store["toast"]>(null);
  const since = useRef("");
  const asked = useRef(new Set<string>());
  const count = useRef(0);
  const running = useRef(false); // claimed at once, so two requests can never start together

  const loadHome = useCallback(async () => {
    if (!since.current) since.current = lastVisit();
    const data = await api<Home>(`/api/home?tz=${encodeURIComponent(TZ)}&since=${encodeURIComponent(since.current)}`);
    setHome(data);
    return data;
  }, []);

  useEffect(() => {
    loadHome()
      .then((data) => {
        if (!data.periods[0].memories) setPeriod("today");
      })
      .catch((exc) => setFailed(exc.message));
  }, [loadHome]);

  const loadBrief = useCallback((key: string, again = false) => {
    if (asked.current.has(key) && !again) return;
    asked.current.add(key);
    setBriefs((b) => ({ ...b, [key]: { loading: true } }));
    api<Brief>("/api/brief", { period: key, tz: TZ, since: since.current })
      // Nothing left in the period (its memories were removed since): an empty summary, not a broken one.
      .then((data) => setBriefs((b) => ({ ...b, [key]: { data: { ...data, summary: data.summary ?? "", entries: data.entries ?? [] }, fresh: !data.kept } })))
      .catch((exc) => {
        asked.current.delete(key);
        setBriefs((b) => ({ ...b, [key]: { error: exc.message } }));
      });
  }, []);

  const seen = useCallback((key: string) => {
    setBriefs((b) => (b[key]?.fresh ? { ...b, [key]: { ...b[key], fresh: false } } : b));
  }, []);

  /** After memory changed: the lists reload at once. Written summaries stay as they are, marked as
   * out of date, and are only rewritten when the person asks. */
  const refresh = useCallback(async () => {
    setBriefs((b) => Object.fromEntries(Object.entries(b).map(([k, v]) => [k, v.data ? { ...v, stale: true } : v])));
    setVersion((v) => v + 1);
    await loadHome().catch(() => {});
  }, [loadHome]);

  const patch = useCallback((id: number, change: (turn: Turn) => Turn) => {
    setTurns((all) => all.map((t) => (t.id === id ? change(t) : t)));
  }, []);

  const say = useCallback(
    (text: string, images: string[] = [], joining = false) => {
      const said = text.trim();
      if (!said && !images.length) return;
      if (busy || running.current) {
        // An answer picked while a long reply is still running is kept and sent when it ends.
        if (said && !images.length && !joining) setQueued(said);
        return;
      }
      running.current = true;
      const id = ++count.current;
      const history = turns.filter((t) => (t.text || t.shows.length) && !t.busy && !t.error).slice(-3).map((t) => ({
        q: t.said || "(sent a picture)",
        // A question it asked with options is part of what it said, so the answer to it makes sense next turn.
        // The server takes at most 6,000 characters; the end of a long reply is what a follow-up is about.
        a: (t.text + t.shows.map((b) => (b.kind === "choices" ? `\nAsked: ${b.title} (${b.options.join(" | ")})` : "")).join("")).slice(-5900),
      }));
      const turn: Turn = { id, said, images, about: pick?.label, steps: [], found: [], seen: [], text: "", changes: [], shows: [], sources: [], followups: [], read: 0, busy: true };
      setTurns((all) => [...all, turn]);
      setBusy(true);
      // A tagged memory goes with this one message; the page of a person or project stays.
      if (pick && (pick.kind === "memory" || pick.from === "graph")) setPick(null);
      graph.seek(null);
      let changed = false;
      const on = (event: AgentEvent) => {
        if (event.type === "stages") patch(id, (t) => ({ ...t, stages: { titles: event.titles, at: 0, note: "", changed: event.titles.map(() => 0) } }));
        else if (event.type === "step") {
          // A long run moving on to its next subject: the graph lets go of the last one and turns to this one.
          if (event.fresh) graph.seek(null);
          if (event.subject) graph.fly(event.subject);
          const stage = event.stage;
          patch(id, (t) => ({
            ...t,
            steps: [...t.steps, event.text],
            stages: t.stages && stage !== undefined ? { ...t.stages, at: stage, note: event.text === t.stages.titles[stage] ? "" : event.text } : t.stages,
          }));
        }
        else if (event.type === "found") {
          graph.seek(event.memories.map((m) => m.id));
          patch(id, (t) => ({ ...t, found: [...t.found, ...event.memories], seen: event.memories.slice(0, 4) }));
        }
        else if (event.type === "text") patch(id, (t) => ({ ...t, text: t.text + event.text }));
        else if (event.type === "show") patch(id, (t) => ({ ...t, shows: [...t.shows, event.block] }));
        else if (event.type === "reset") patch(id, (t) => ({ ...t, text: "" }));
        else if (event.type === "change") {
          changed = true;
          graph.beat(event.change.id);
          patch(id, (t) => ({
            ...t,
            changes: [...t.changes, event.change],
            stages: t.stages && { ...t.stages, changed: t.stages.changed.map((n, i) => (i === t.stages!.at ? n + 1 : n)) },
          }));
        } else if (event.type === "undone") {
          patch(id, (t) => ({ ...t, changes: t.changes.map((c, i) => (i === event.at ? { ...c, undone: true } : c)) }));
        } else if (event.type === "error") {
          graph.seek(null);
          patch(id, (t) => ({ ...t, busy: false, error: event.text }));
        } else if (event.type === "done") {
          graph.keep(event.sources.map((s) => s.id));
          patch(id, (t) => ({ ...t, busy: false, text: event.answer, sources: event.sources, followups: event.followups, read: event.read }));
        }
      };
      const dream = joining || said === "/dream";
      const seenIt = () =>
        dreamState().then(
          (d) => {
            if (d.id) kept.set("om.dream", d.id);
          },
          () => {},
        );
      const lastRun = kept.get("om.dream");
      const again = async (tries: number): Promise<void> => {
        // The line to a dream broke, not the dream: it runs on the server, which keeps a finished run's
        // report for an hour, so the page looks for the run and follows it again from the start.
        for (let n = 0; n < 4; n++) {
          await new Promise((r) => setTimeout(r, 2500));
          const state = await dreamState().catch(() => null);
          if (!state) continue; // the server is still coming back
          if (!state.id) break; // it restarted, and the run went with it
          // The run on the server is an earlier one already seen: this one never started.
          if (!joining && !state.running && state.id === lastRun) throw new Error("The dream couldn't start. Try again in a minute.");
          patch(id, (t) => ({ ...t, steps: [], found: [], seen: [], text: "", changes: [], shows: [], stages: undefined }));
          // A long run outlasts any one connection: while it is still running the page keeps joining it again.
          return followDream(on).then(seenIt, (exc) => (state.running ? again(tries) : tries > 1 ? again(tries - 1) : Promise.reject(exc)));
        }
        throw new Error("The dream was cut off because the server restarted. Everything it changed up to then is kept. Start it again to carry on.");
      };
      (joining
        ? followDream(on)
        : converse(
        {
          question: said,
          images: images.map((url) => ({ media_type: url.slice(5, url.indexOf(";")), data: url.slice(url.indexOf(",") + 1) })),
          history,
          subject: pick?.kind === "subject" ? pick.id : null, focus: pick?.kind === "memory" ? pick.id : null,
        },
        on,
      ))
        .then(() => {
          if (dream) seenIt();
        })
        .catch((exc) => {
          // Refused outright (too much running already): nothing started, so there is nothing to join.
          if (!dream || (exc as { status?: number }).status === 400) throw exc;
          return again(3);
        })
        .catch((exc) => {
          graph.seek(null);
          patch(id, (t) => ({ ...t, busy: false, error: exc.message }));
        })
        .finally(() => {
          patch(id, (t) => ({ ...t, busy: false }));
          running.current = false;
          setBusy(false);
          if (changed) refresh();
        });
    },
    [busy, turns, pick, patch, refresh],
  );

  useEffect(() => {
    if (busy || !queued) return;
    setQueued(null);
    say(queued);
  }, [busy, queued, say]);

  // A dream belongs to the server: after a reload, or on another device, the page joins the one that is
  // running, or shows the report of one that ended while nobody was looking.
  const joined = useRef(false);
  useEffect(() => {
    if (joined.current || busy) return;
    joined.current = true;
    dreamState().then((d) => {
      if (d.id && (d.running || kept.get("om.dream") !== d.id)) say("/dream", [], true);
    }, () => {});
  }, [busy, say]);

  const undo = useCallback(
    (turn: number, change: Change) => {
      api("/api/undo", { kind: change.kind, id: change.id, before: change.before ?? null, label: change.label, to: change.to ?? null })
        .then(() => {
          patch(turn, (t) => ({ ...t, changes: t.changes.map((c) => (c === change ? { ...c, undone: true } : c)) }));
          refresh();
        })
        .catch((exc) => setToast({ text: exc.message }));
    },
    [patch, refresh],
  );

  const planAction = useCallback(
    async (id: string, change: { status?: string; due?: string }) => {
      try {
        const out = await api<{ label: string; before: { status: string; due: string | null } }>("/api/plan", { id, ...change });
        const back = change.status ? { status: out.before.status } : { due: out.before.due ?? undefined };
        const text = change.status === "done" ? "Marked done" : change.status === "dropped" ? "Dropped" : "Moved";
        setToast({
          text: `${text}: ${out.label}`,
          undo: () => {
            setToast(null);
            api("/api/plan", { id, ...back })
              .then(refresh)
              .catch((exc) => setToast({ text: (exc as Error).message }));
          },
        });
        await refresh();
      } catch (exc) {
        setToast({ text: (exc as Error).message });
      }
    },
    [refresh],
  );

  useEffect(() => {
    if (!toast) return;
    const timer = setTimeout(() => setToast(null), 7000);
    return () => clearTimeout(timer);
  }, [toast]);

  const value = useMemo<Store>(
    () => ({
      home, failed, period, setPeriod, reading, setReading, briefs, loadBrief, seen, refresh, version, pick, setPick, turns, busy, say,
      clear: () => {
        graph.seek(null);
        setTurns([]);
      },
      undo, planAction, toast,
      dismiss: () => setToast(null),
    }),
    [home, failed, period, reading, briefs, loadBrief, seen, refresh, version, pick, turns, busy, say, undo, planAction, toast],
  );
  return <Ctx.Provider value={value}>{children}</Ctx.Provider>;
}
