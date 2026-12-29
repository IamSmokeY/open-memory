"use client";

import { useCallback, useEffect, useRef, useState } from "react";
import { api } from "@/lib/api";
import { graph } from "@/lib/graph";
import { colorOf, plural } from "@/lib/format";
import { useStore } from "@/lib/store";

// The colours the graph gives each kind of memory.
const TYPE: Record<string, string> = {
  decision: "#d08a1e",
  preference: "#e0598f",
  insight: "#c84fe0",
  event: "#1a96d4",
};

function short(iso: string) {
  const s = (Date.now() - new Date(iso).getTime()) / 1000;
  if (s < 3600) return `${Math.max(1, Math.floor(s / 60))}m`;
  if (s < 86400) return `${Math.floor(s / 3600)}h`;
  const d = Math.floor(s / 86400);
  return d < 30 ? `${d}d` : new Date(iso).toLocaleDateString();
}

type About = { id: string; label: string; type?: string };
type Item = {
  id: string;
  type: string;
  label: string;
  status: string;
  created_at: string;
  excerpt?: string;
  about: About[];
  basis?: number;
};
type Page = { items: Item[]; next: string | null; total: number };

/** Every memory, newest first. A name on a card narrows the list to that person, project or app. */
export function Feed() {
  const [items, setItems] = useState<Item[] | null>(null);
  const [next, setNext] = useState<string | null>(null);
  const [total, setTotal] = useState(0);
  const [only, setOnly] = useState<About | null>(null);
  const [failed, setFailed] = useState("");
  const loading = useRef(false);
  const end = useRef<HTMLDivElement>(null);
  const { version } = useStore();

  const url = useCallback(
    (before?: string | null) => {
      const q = new URLSearchParams();
      if (before) q.set("before", before);
      if (only) q.set(only.type === "assistant" ? "by" : "about", only.id);
      return `/api/feed?${q}`;
    },
    [only],
  );

  // Which list is on screen: a page asked for under another filter, or before a change, is not added to it.
  const list = useRef(0);
  const asked = useRef<typeof url | null>(null);
  useEffect(() => {
    let live = true;
    const mine = ++list.current;
    loading.current = false;
    setNext(null);
    // Another filter starts from nothing; after a change to memory the list stays up while it reloads.
    if (asked.current !== url) setItems(null);
    asked.current = url;
    api<Page>(url())
      .then((out) => {
        if (!live) return;
        setFailed("");
        setItems(out.items);
        setNext(out.next);
        setTotal(out.total);
      })
      .catch((exc) => live && setFailed(exc.message));
    return () => {
      live = false;
    };
  }, [url, version]);

  const more = useCallback(() => {
    if (!next || loading.current) return;
    loading.current = true;
    const mine = list.current;
    api<Page>(url(next))
      .then((out) => {
        if (mine !== list.current) return;
        setItems((now) => {
          const have = new Set((now || []).map((i) => i.id));
          return [...(now || []), ...out.items.filter((i) => !have.has(i.id))];
        });
        setNext(out.next);
      })
      .catch(() => {})
      .finally(() => {
        if (mine === list.current) loading.current = false;
      });
  }, [next, url]);

  // The next page loads as the end of the list comes near.
  useEffect(() => {
    const node = end.current;
    if (!node) return;
    const seen = new IntersectionObserver(
      (entries) => entries[0].isIntersecting && more(),
      { rootMargin: "300px" },
    );
    seen.observe(node);
    return () => seen.disconnect();
  }, [more, items]);

  if (failed) return <p className="error pad">{failed}</p>;

  return (
    <div className="feed-page">
      <div className="feed-top">
        {only ? (
          <button type="button" className="only" onClick={() => setOnly(null)}>
            <span className="dot" style={{ background: colorOf(only.id) }} />
            {only.label}
            <span aria-hidden="true">✕</span>
          </button>
        ) : (
          <span>{items ? plural(total, "memory") : ""}</span>
        )}
      </div>
      {!items && (
        <div className="pad">
          <div className="skel" />
          <div className="skel" style={{ width: "82%" }} />
          <div className="skel" style={{ width: "64%" }} />
        </div>
      )}
      {items && items.length === 0 && (
        <p className="pad quiet">Nothing here yet.</p>
      )}
      {items?.map((m) => (
        <div
          key={m.id}
          role="button"
          tabIndex={0}
          className="mem"
          onClick={() => graph.select(m.id)}
          onKeyDown={(e) => e.key === "Enter" && graph.select(m.id)}
          onMouseEnter={() => graph.hover(m.id)}
          onMouseLeave={() => graph.hover(null)}
        >
          <p>{(m.excerpt || m.label).trim()}</p>
          <div className="mem-meta">
            <span
              className="kind"
              style={
                { "--c": TYPE[m.type] || "#7c6cf0" } as React.CSSProperties
              }
            >
              {m.type}
              {m.status !== "active" ? ` · ${m.status}` : ""}
            </span>
            {m.about.length > 0 && (
              <span className="on">
                {m.about.map((a) => (
                  <button
                    key={a.id}
                    type="button"
                    onClick={(e) => {
                      e.stopPropagation();
                      setOnly(a);
                    }}
                  >
                    {a.label}
                  </button>
                ))}
              </span>
            )}
            <time title={new Date(m.created_at).toLocaleString()}>
              {short(m.created_at)}
            </time>
          </div>
        </div>
      ))}
      <div ref={end} />
    </div>
  );
}
