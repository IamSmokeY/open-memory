"use client";

import Link from "next/link";
import { usePathname, useRouter } from "next/navigation";
import { useEffect, useRef, useState } from "react";
import { useBack } from "@/lib/back";
import { graph } from "@/lib/graph";
import { StoreProvider, useStore } from "@/lib/store";
import { Agent } from "./Conversation";

type Me = { auth_enabled: boolean; signed_in: boolean; version?: string; profile: { name: string; email: string; picture?: string } | null };

/** Who is signed in, their connected apps, and the way out. */
function Account({ me }: { me: Me }) {
  const [open, setOpen] = useState(false);
  const box = useRef<HTMLDivElement>(null);
  useEffect(() => {
    if (!open) return;
    const away = (e: MouseEvent) => !box.current?.contains(e.target as Node) && setOpen(false);
    const esc = (e: KeyboardEvent) => e.key === "Escape" && setOpen(false);
    document.addEventListener("mousedown", away);
    document.addEventListener("keydown", esc);
    return () => {
      document.removeEventListener("mousedown", away);
      document.removeEventListener("keydown", esc);
    };
  }, [open]);
  const p = me.profile;
  const initial = (p?.name || p?.email || "").trim()[0]?.toUpperCase();
  const face = p?.picture ? (
    <img src={p.picture} alt="" referrerPolicy="no-referrer" />
  ) : initial ? (
    <span>{initial}</span>
  ) : (
    <svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2" strokeLinecap="round" aria-hidden="true">
      <circle cx="12" cy="8" r="4" />
      <path d="M4 20c1.5-3.5 4.5-5 8-5s6.5 1.5 8 5" />
    </svg>
  );
  const [stuck, setStuck] = useState(false);
  const signOut = async () => {
    const res = await fetch("/api/logout", { method: "POST", headers: { "Content-Type": "application/json" }, body: "{}" }).catch(() => null);
    if (res?.ok) location.reload();
    else setStuck(true);
  };
  return (
    <div className="account" ref={box}>
      <button type="button" className="face" aria-label="Account" title="Account" aria-haspopup="true" aria-expanded={open} onClick={() => setOpen(!open)}>
        {face}
      </button>
      {open && (
        <div className="account-menu" role="dialog" aria-label="Account">
          <div className="who">
            <span className="face">{face}</span>
            <span>
              <b>{p ? p.name || p.email : "This computer"}</b>
              {p?.name && <small>{p.email}</small>}
            </span>
          </div>
          <button
            type="button"
            onClick={() => {
              setOpen(false);
              graph.connect();
            }}
          >
            Connected apps
          </button>
          {p && (
            <button type="button" className="out" onClick={signOut}>
              {stuck ? "Couldn't sign out. Try again" : "Sign out"}
            </button>
          )}
          {me.version && <small className="version">{me.version}</small>}
        </div>
      )}
    </div>
  );
}

function Frame({ me, children }: { me: Me; children: React.ReactNode }) {
  const path = usePathname();
  const router = useRouter();
  const { toast, dismiss, pick, setPick, reading, setReading } = useStore();
  // The panel beside the graph: open, wide for long reading, or shut to a small pill.
  const [shut, setShut] = useState(false);
  const shape = shut ? "shut" : reading ? "wide" : "open";

  // Going somewhere (a project, back to the summary) brings the panel up on that page.
  const first = useRef(true);
  useEffect(() => {
    if (first.current) {
      first.current = false;
      if (path.startsWith("/graph")) setShut(true);
      return;
    }
    setShut(path.startsWith("/graph")); // the graph's own address has no panel to show
  }, [path]);
  // What is open in the graph is a step in the browser's history: the graph reports each thing it
  // opens or closes, and Back or Forward put the graph on whatever that step held.
  const [opened, setOpened] = useBack("m");
  const showing = useRef<string | null>(null);
  useEffect(() => {
    // Whatever is open in the graph is also what the agent takes "this" to mean.
    const told = (id: string | null, label?: string, kind?: string) => {
      const was = showing.current;
      if (id && id === was) return; // the graph redrew with the same thing open: what is tagged stays
      showing.current = id;
      // On a phone the panel covers the graph, so it steps aside for what was just opened.
      if (id && window.innerWidth <= 720) setShut(true);
      setOpened(id);
      if (id && label) setPick({ kind: kind === "entity" ? "subject" : "memory", id, label, from: "graph" });
      // Closed, or something the graph has no name for: what was picked from the graph before no longer stands.
      else setPick((now) => (now?.from === "graph" && now.id === was ? null : now));
    };
    (window as Window & { omSelected?: typeof told }).omSelected = told;
    return () => void delete (window as Window & { omSelected?: typeof told }).omSelected;
  }, [setOpened, setPick]);
  useEffect(() => {
    if (opened === showing.current) return;
    if (opened === null) return void graph.close();
    // On a fresh load the graph may still be starting, so keep trying for a while.
    let tries = 0;
    const timer = setInterval(() => {
      if (graph.select(opened) || ++tries > 60) clearInterval(timer);
    }, 500);
    if (graph.select(opened)) clearInterval(timer);
    return () => clearInterval(timer);
  }, [opened]);
  useEffect(() => {
    if (pick?.kind === "subject" && pick.from !== "graph") graph.fly(pick.id);
  }, [pick]);
  // The connected-apps window lives in the graph's frame; while it is up, it has the whole screen.
  const [modal, setModal] = useState(false);
  useEffect(() => {
    (window as Window & { omModal?: (on: boolean) => void }).omModal = setModal;
    return () => void delete (window as Window & { omModal?: unknown }).omModal;
  }, []);

  return (
    <div className={`app ${shape}${opened ? " detail" : ""}${modal ? " modal" : ""}`}>
      <iframe className="graph" title="Graph" src="/legacy/index.html" />
      <section className={`sheet${shape === "wide" ? " wide" : ""}`} hidden={shape === "shut"}>
        <header className="sheet-head">
          <Link className="brand" href="/">
            <img src="/logo.svg" alt="" width={20} height={20} />
            Open Memory
          </Link>
          <nav className="tabs">
            <Link href="/" className={path === "/" ? "on" : ""}>
              Summary
            </Link>
            <Link href="/feed" className={path.startsWith("/feed") ? "on" : ""}>
              Feed
            </Link>
          </nav>
{(shape === "wide" || path !== "/") && (
                      <button type="button" className="icon size" aria-label={shape === "wide" ? "Narrower" : "Wider"} title={shape === "wide" ? "Narrower" : "Wider"} onClick={() => setReading(!reading)}>
              <svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2" strokeLinecap="round" strokeLinejoin="round" aria-hidden="true">
                {shape === "wide" ? <path d="M9 6l-5 6 5 6M15 6l5 6-5 6" transform="translate(24 0) scale(-1 1)" /> : <path d="M9 6l-5 6 5 6M15 6l5 6-5 6" />}
              </svg>
            </button>
          )}
          <Account me={me} />
          <button type="button" className="icon" aria-label="Show the graph" title="Show the graph" onClick={() => setShut(true)}>
            <svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2" strokeLinecap="round" strokeLinejoin="round" aria-hidden="true">
              <path d="M15 6l-6 6 6 6" />
            </svg>
          </button>
        </header>
        <div className="reading">{children}</div>
      </section>
      {shape === "shut" && (
        <button
          type="button"
          className="pill"
          onClick={() => {
            setShut(false);
            if (path.startsWith("/graph")) router.push("/");
          }}
        >
          <img src="/logo.svg" alt="" width={20} height={20} />
          Open Memory
          <svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2" strokeLinecap="round" strokeLinejoin="round" aria-hidden="true">
            <path d="M9 6l6 6-6 6" />
          </svg>
        </button>
      )}
      <Agent />
      {toast && (
        <div className="toast" role="status">
          <span>{toast.text}</span>
          {toast.undo && (
            <button type="button" onClick={toast.undo}>
              Undo
            </button>
          )}
          <button type="button" aria-label="Dismiss" onClick={dismiss}>
            ✕
          </button>
        </div>
      )}
    </div>
  );
}

export function Shell({ children }: { children: React.ReactNode }) {
  // Where sign-in is on, nothing of the app shows until the person is signed in: the viewer's own
  // sign-in screen takes the whole window, and reloads this page once it has a session.
  const [who, setWho] = useState<"wait" | "in" | "out">("wait");
  const [me, setMe] = useState<Me>({ auth_enabled: false, signed_in: true, profile: null });
  useEffect(() => {
    fetch("/api/me", { cache: "no-store" })
      .then((res) => res.json())
      .then(
        (me) => {
          setMe(me);
          setWho(me.auth_enabled && !me.signed_in ? "out" : "in");
        },
        () => setWho("in"), // unreachable server: the pages say so themselves
      );
  }, []);
  useEffect(() => {
    if (who !== "in") return;
    const mine = me.profile?.email ?? "";
    const check = () => {
      if (document.visibilityState !== "visible") return;
      fetch("/api/me", { cache: "no-store" })
        .then((res) => (res.ok ? res.json() : null))
        .then(
          (now) => {
            if (now && ((now.auth_enabled && !now.signed_in) || (now.profile?.email ?? "") !== mine)) location.reload();
          },
          () => {},
        );
    };
    document.addEventListener("visibilitychange", check);
    window.addEventListener("focus", check);
    return () => {
      document.removeEventListener("visibilitychange", check);
      window.removeEventListener("focus", check);
    };
  }, [who, me]);
  if (who === "wait") return null;
  if (who === "out") return <iframe className="graph" title="Sign in" src="/legacy/index.html" />;
  return (
    <StoreProvider>
      <Frame me={me}>{children}</Frame>
    </StoreProvider>
  );
}
