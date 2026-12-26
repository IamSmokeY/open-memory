"use client";

import { useEffect, useMemo, useRef, useState } from "react";
import { createPortal } from "react-dom";
import { api, TZ, type Source } from "@/lib/api";
import { colorOf, time } from "@/lib/format";
import { graph } from "@/lib/graph";

type Saved = Source & { project: string; day: number };
type TrendData = { days: string[]; projects: { id: string; label: string; counts: number[] }[]; memories: Saved[] };

// Ninety days is drawn a week to a point, so it covers thirteen whole weeks. Everything is fetched
// once at that length and the shorter ranges are cut from it, so switching range never waits.
const FETCHED = 91;
const RANGES = [
  { key: "14", label: "14 days", days: 14, step: 1 },
  { key: "30", label: "30 days", days: 30, step: 1 },
  { key: "90", label: "90 days", days: 91, step: 7 },
];
const H = 280;
const PAD = { left: 34, right: 14, top: 14, bottom: 26 };
const short = new Intl.DateTimeFormat(undefined, { day: "numeric", month: "short" });
const date = (iso: string) => new Date(`${iso}T12:00:00`);

function curve(pts: [number, number][]) {
  let d = `M${pts[0][0]},${pts[0][1]}`;
  for (let i = 1; i < pts.length; i++) {
    const [x0, y0] = pts[i - 1];
    const [x1, y1] = pts[i];
    const mid = (x0 + x1) / 2;
    d += ` C${mid},${y0} ${mid},${y1} ${x1},${y1}`;
  }
  return d;
}

/** The projects chart at full size, floating over the graph: pick a range, switch projects on and off,
 * point at a day for its counts, click it for what was saved. */
export function TrendWindow({ onClose }: { onClose: () => void }) {
  const [range, setRange] = useState(RANGES[0]);
  const [data, setData] = useState<TrendData | null>(null);
  const [failed, setFailed] = useState("");
  const [picked, setPicked] = useState<Record<string, boolean>>({});
  const [hot, setHot] = useState<string | null>(null);
  const [at, setAt] = useState<number | null>(null);
  const [pin, setPin] = useState<number | null>(null);
  const [rest, setRest] = useState(false);
  const [width, setWidth] = useState(760);
  const box = useRef<HTMLDivElement>(null);
  const plot = useRef<HTMLDivElement>(null);

  useEffect(() => {
    let live = true;
    api<TrendData>(`/api/trend?days=${FETCHED}&tz=${encodeURIComponent(TZ)}`)
      .then((d) => live && setData(d))
      .catch((e: Error) => live && setFailed(e.message));
    return () => {
      live = false;
    };
  }, []);

  const choose = (r: (typeof RANGES)[number]) => {
    setRange(r);
    setPin(null);
    setAt(null);
  };

  useEffect(() => {
    const key = (e: KeyboardEvent) => e.key === "Escape" && onClose();
    const down = (e: MouseEvent) => {
      const el = e.target as HTMLElement;
      if (!box.current?.contains(el) && !el.closest(".grow, .trend")) onClose();
    };
    // A click on the graph lands in its frame, which the page only sees as losing focus to it.
    const blur = () => setTimeout(() => document.activeElement?.tagName === "IFRAME" && onClose(), 0);
    document.addEventListener("keydown", key);
    document.addEventListener("mousedown", down);
    window.addEventListener("blur", blur);
    return () => {
      document.removeEventListener("keydown", key);
      document.removeEventListener("mousedown", down);
      window.removeEventListener("blur", blur);
    };
  }, [onClose]);

  useEffect(() => {
    if (!plot.current) return;
    const watch = new ResizeObserver(([entry]) => setWidth(Math.round(entry.contentRect.width)));
    watch.observe(plot.current);
    return () => watch.disconnect();
  }, []);

  const heat = (id: string | null) => {
    setHot(id);
    graph.hover(id);
  };
  useEffect(() => () => void graph.hover(null), []);

  const view = useMemo(() => {
    if (!data) return null;
    const { step } = range;
    const from = data.days.length - range.days;
    const days = data.days.slice(from);
    const n = Math.ceil(days.length / step);
    const bucket = (day: number) => Math.floor((day - from) / step);
    const lines = data.projects.map((p) => {
      const counts = p.counts.slice(from);
      return {
        id: p.id,
        label: p.label,
        total: counts.reduce((a, b) => a + b, 0),
        v: Array.from({ length: n }, (_, b) => counts.slice(b * step, (b + 1) * step).reduce((a, c) => a + c, 0)),
      };
    });
    // Which six are busiest depends on the range; the chips keep one order so they don't jump about.
    const busiest = new Set([...lines].sort((a, b) => b.total - a.total).slice(0, 6).map((l) => l.id));
    const labels = Array.from({ length: n }, (_, b) => {
      const first = date(days[b * step]);
      const last = date(days[Math.min(days.length, (b + 1) * step) - 1]);
      return step === 1 ? short.format(first) : `${short.format(first)} – ${short.format(last)}`;
    });
    return { n, bucket, lines, labels, busiest };
  }, [data, range]);

  // The six busiest of the range are drawn unless the person has switched one on or off themselves.
  const off = new Set((view?.lines ?? []).filter((l) => !(picked[l.id] ?? (view?.busiest.has(l.id) && l.total > 0))).map((l) => l.id));
  const shown = view?.lines.filter((l) => !off.has(l.id)) ?? [];
  const peak = Math.max(2, ...shown.flatMap((l) => l.v));
  const top = peak <= 4 ? 4 : Math.ceil(peak / 4) * 4;
  const n = view?.n ?? 2;
  const inner = Math.max(10, width - PAD.left - PAD.right);
  const x = (i: number) => PAD.left + (i / (n - 1)) * inner;
  const y = (v: number) => PAD.top + (1 - v / top) * (H - PAD.top - PAD.bottom);

  // Chips go busiest first. The eight busiest always show, with anything switched on by hand; the
  // long tail of things saved about once or twice waits behind "more".
  const ranked = [...(view?.lines ?? [])].filter((l) => l.total > 0).sort((a, b) => b.total - a.total);
  const small = ranked.filter((l, i) => i >= 8 && !picked[l.id]);
  const chips = rest ? ranked : ranked.filter((l) => !small.includes(l));

  // Until a day is clicked, the list shows the latest one that has something in it.
  const latest = view ? Math.max(0, ...shown.flatMap((l) => l.v.map((v, i) => (v ? i : 0)))) : 0;
  const open = pin ?? latest;
  const seen = new Set<string>();
  const saved = (data?.memories ?? []).filter((m) => {
    if (!view || view.bucket(m.day) !== open || off.has(m.project) || seen.has(m.id)) return false;
    seen.add(m.id);
    return true;
  });
  const every = Math.max(1, Math.ceil(n / Math.max(2, Math.floor(inner / 86))));

  const move = (e: React.MouseEvent<SVGSVGElement>) => {
    const left = e.clientX - e.currentTarget.getBoundingClientRect().left;
    setAt(Math.max(0, Math.min(n - 1, Math.round(((left - PAD.left) / inner) * (n - 1)))));
  };
  const flip = (id: string) => setPicked((was) => ({ ...was, [id]: off.has(id) }));

  return createPortal(
    <div className="trendwin" ref={box} role="dialog" aria-label="Projects over time">
      <header>
        <b>Projects</b>
        <span className="seg">
          {RANGES.map((r) => (
            <button key={r.key} type="button" className={r === range ? "on" : ""} onClick={() => choose(r)}>
              {r.label}
            </button>
          ))}
        </span>
        <button type="button" className="shut" aria-label="Close" onClick={onClose}>
          <svg viewBox="0 0 16 16" width="14" height="14" aria-hidden="true">
            <path d="M4 4l8 8M12 4l-8 8" stroke="currentColor" strokeWidth="1.5" strokeLinecap="round" />
          </svg>
        </button>
      </header>

      <div className="plot" ref={plot}>
        {failed && <p className="error">{failed}</p>}
        {view && !failed && (
          <>
            <svg width={width} height={H} onMouseMove={move} onMouseLeave={() => setAt(null)} onClick={() => at !== null && setPin(at)}>
              {[0, 0.25, 0.5, 0.75, 1].map((f) => (
                <g key={f}>
                  <line x1={PAD.left} x2={width - PAD.right} y1={y(top * f)} y2={y(top * f)} className={f ? "rule" : "base"} />
                  <text x={PAD.left - 8} y={y(top * f) + 3.5} textAnchor="end" className="tick">
                    {top * f}
                  </text>
                </g>
              ))}
              {view.labels.map((label, i) =>
                (n - 1 - i) % every === 0 ? (
                  <text key={i} x={x(i)} y={H - 7} textAnchor={i === n - 1 ? "end" : i === 0 ? "start" : "middle"} className="tick">
                    {i === n - 1 && range.step === 1 ? "Today" : label.split(" – ")[0]}
                  </text>
                ) : null,
              )}
              <line x1={x(open)} x2={x(open)} y1={PAD.top} y2={H - PAD.bottom} className="pinned" />
              {at !== null && at !== open && <line x1={x(at)} x2={x(at)} y1={PAD.top} y2={H - PAD.bottom} className="guide" />}
              <g key={range.key} className="lines">
              {shown.map((l) => {
                const d = curve(l.v.map((v, i) => [x(i), y(v)]));
                const on = hot === l.id;
                return (
                  <g key={l.id} className={hot ? (on ? "on" : "off") : ""} onMouseEnter={() => heat(l.id)} onMouseLeave={() => heat(null)}>
                    {on && <path d={`${d} L${x(n - 1)},${y(0)} L${x(0)},${y(0)} Z`} fill={colorOf(l.id)} className="fill" />}
                    <path d={d} stroke={colorOf(l.id)} className="line" />
                    <path d={d} className="hit" />
                    {[at, open].map((i, k) =>
                      i !== null && l.v[i] > 0 && (k === 0 || at !== open) ? (
                        <circle key={k} cx={x(i)} cy={y(l.v[i])} r="3.5" fill={colorOf(l.id)} className="point" />
                      ) : null,
                    )}
                  </g>
                );
              })}
              </g>
            </svg>
            {at !== null && (
              <div className={`tip ${x(at) > width / 2 ? "left" : ""}`} style={x(at) > width / 2 ? { right: width - x(at) + 12 } : { left: x(at) + 12 }}>
                <b>{view.labels[at]}</b>
                {shown
                  .filter((l) => l.v[at] > 0)
                  .sort((a, b) => b.v[at] - a.v[at])
                  .map((l) => (
                    <span key={l.id}>
                      <i style={{ background: colorOf(l.id) }} />
                      {l.label}
                      <em>{l.v[at]}</em>
                    </span>
                  ))}
                {!shown.some((l) => l.v[at] > 0) && <span className="none">Nothing saved</span>}
              </div>
            )}
          </>
        )}
      </div>

      {view && !failed && (
        <>
          <div className="chips">
            {chips.map((l) => (
              <button
                key={l.id}
                type="button"
                className={off.has(l.id) ? "out" : ""}
                aria-pressed={!off.has(l.id)}
                onClick={() => flip(l.id)}
                onMouseEnter={() => !off.has(l.id) && heat(l.id)}
                onMouseLeave={() => heat(null)}
              >
                <i style={{ background: colorOf(l.id), borderColor: colorOf(l.id) }} />
                {l.label}
                <em>{l.total}</em>
              </button>
            ))}
            {small.length > 0 && (
              <button type="button" className="rest" aria-expanded={rest} onClick={() => setRest(!rest)}>
                {rest ? "Fewer" : `${small.length} more`}
              </button>
            )}
          </div>
          <section className="saved">
            <h3>
              {view.labels[open]}
              <small>{saved.length}</small>
            </h3>
            <ul>
              {saved.map((m) => (
                <li key={m.id}>
                  <button
                    type="button"
                    onMouseEnter={() => graph.hover(m.id)}
                    onMouseLeave={() => graph.hover(null)}
                    onClick={() => {
                      if (graph.select(m.id)) onClose();
                    }}
                  >
                    <i style={{ background: colorOf(m.project) }} />
                    <span>{m.label}</span>
                    <time>{range.step === 1 ? time(m.created_at) : short.format(new Date(m.created_at))}</time>
                  </button>
                </li>
              ))}
              {saved.length === 0 && <li className="none">Nothing saved</li>}
            </ul>
          </section>
        </>
      )}
    </div>,
    document.body,
  );
}
