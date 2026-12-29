"use client";

import Link from "next/link";
import { useCallback, useEffect, useState } from "react";
import type { Brief, Entry, Project } from "@/lib/api";
import { ago, appOf, colorOf, daysAgo, day, longDate, plural, time, when } from "@/lib/format";
import { useBack } from "@/lib/back";
import { graph } from "@/lib/graph";
import { PERIODS, useStore } from "@/lib/store";
import { Bars, PlanRow } from "./Rail";
import { TrendWindow } from "./TrendWindow";

/** Text that writes itself in when it is new, and is simply there when it isn't. */
export function Written({ text, fresh, onDone, className }: { text: string; fresh: boolean; onDone?: () => void; className?: string }) {
  const [shown, setShown] = useState(fresh ? 0 : text.length);
  useEffect(() => {
    if (!fresh) return setShown(text.length);
    if (window.matchMedia("(prefers-reduced-motion: reduce)").matches) {
      setShown(text.length);
      onDone?.();
      return;
    }
    const step = Math.max(3, Math.ceil(text.length / 120));
    const timer = setInterval(() => {
      setShown((n) => {
        if (n + step >= text.length) {
          clearInterval(timer);
          queueMicrotask(() => onDone?.()); // after this update, not inside it
          return text.length;
        }
        return n + step;
      });
    }, 24);
    return () => clearInterval(timer);
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [text, fresh]);
  const writing = shown < text.length;
  return (
    <p className={className}>
      {writing ? text.slice(0, text.lastIndexOf(" ", shown) + 1 || shown) : text}
      {writing && <span className="caret" />}
    </p>
  );
}

function EntryRow({ entry }: { entry: Entry }) {
  const { pick, setPick } = useStore();
  const [open, setOpen] = useState(false);
  const first = entry.sources[0];
  const picked = Boolean(first && pick?.id === first.id);
  const name = entry.subject?.label || entry.name || "You";
  const apps = [...new Set(entry.sources.map((s) => appOf(s.created_by)))].join(", ");
  const sameDay = day(entry.first_at) === day(entry.last_at);
  return (
    <li className={`entry${picked ? " picked" : ""}`}>
      <div className="gutter">
        <span>{sameDay ? time(entry.last_at) : day(entry.last_at)}</span>
        {day(entry.last_at) !== "Today" && sameDay && <small>{day(entry.last_at)}</small>}
      </div>
      <div className="body">
        <div className="line">
          <span className="dot" style={{ background: entry.subject ? colorOf(entry.subject.id) : "var(--line-strong)" }} />
          {entry.subject ? <Link href={`/project?id=${entry.subject.id}`}>{name}</Link> : <span className="who">{name}</span>}
          {entry.tag && <span className="tag">{entry.tag}</span>}
        </div>
        <p>{entry.text}</p>
        <div className="foot">
          <button type="button" aria-expanded={open} onClick={() => setOpen(!open)}>
            {plural(entry.sources.length, "memory")} · {apps}
          </button>
          {first && (
            <button type="button" className="askit" onClick={() => setPick(picked ? null : { kind: "memory", id: first.id, label: `${name}: ${entry.tag || first.label}` })}>
              {picked ? "Selected" : "Ask about this"}
            </button>
          )}
        </div>
        {open && (
          <ol className="sources">
            {entry.sources.map((s) => (
              <li key={s.id}>
                <button type="button" onClick={() => setPick({ kind: "memory", id: s.id, label: s.label })}>
                  <span>{s.label}</span>
                  <small>
                    {appOf(s.created_by)} · {when(s.created_at)}
                  </small>
                </button>
              </li>
            ))}
          </ol>
        )}
      </div>
    </li>
  );
}

/** Each project at a glance: how busy it has been, where it stands and what is still open. */
function Topics({ projects }: { projects: Project[] }) {
  const [all, setAll] = useState(false);
  if (!projects.length) return null;
  const shown = all ? projects : projects.slice(0, 4);
  return (
    <section className="topics">
      <h2>Projects</h2>
      <div className="cards">
        {shown.map((p) => {
          const top = Math.max(1, ...p.bars);
          const week = p.bars.slice(-7).reduce((a, b) => a + b, 0);
          return (
            <Link key={p.id} href={`/project?id=${p.id}`} className="card">
              <span className="head">
                <span className="dot" style={{ background: colorOf(p.id) }} />
                <b>{p.label}</b>
                <small>{ago(p.last_at)}</small>
              </span>
              <span className="chart" aria-hidden="true">
                {p.bars.map((n, i) => (
                  <i key={i} className={n ? "" : "z"} style={n ? { height: `${Math.max(12, (n / top) * 100)}%`, background: colorOf(p.id) } : undefined} />
                ))}
              </span>
              <span className="nums">
                {plural(p.memories, "memory")} · {week ? `${week} this week` : "quiet this week"}
              </span>
              {(p.stands || p.latest) && <span className="stands">{p.stands || p.latest}</span>}
              {p.open && (
                <span className="open">
                  <em>Open</em> {p.open}
                </span>
              )}
            </Link>
          );
        })}
      </div>
      {projects.length > 4 && (
        <button type="button" className="more" onClick={() => setAll(!all)}>
          {all ? "Fewer" : `All ${projects.length} projects`}
        </button>
      )}
    </section>
  );
}

/** Every memory and subject a written summary drew on. */
const touched = (brief: Brief) => [...new Set(brief.entries.flatMap((e) => [...e.sources.map((s) => s.id), ...(e.subject ? [e.subject.id] : [])]))];

const axis = new Intl.DateTimeFormat(undefined, { day: "numeric", month: "short" });
const W = 340;
const H = 96;

/** A smooth line through the points, flat at each one so it never dips below zero. */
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

/** Each project's fourteen days as one line, evened out over three days so the trend shows rather than the spikes. */
function Trend({ projects, hot, onHot, onOpen }: { projects: Project[]; hot: string | null; onHot: (id: string | null) => void; onOpen: () => void }) {
  const lines = projects.map((p) => ({
    p,
    v: p.bars.map((_, i) => (p.bars[i] + (p.bars[i - 1] ?? 0) + (p.bars[i - 2] ?? 0)) / 3),
  }));
  const top = Math.max(1, ...lines.flatMap((l) => l.v));
  const n = lines[0]?.v.length ?? 14;
  const at = (v: number, i: number): [number, number] => [(i / (n - 1)) * W, H - 3 - (v / top) * (H - 10)];
  return (
    <div className="trend">
      <svg viewBox={`0 0 ${W} ${H}`} preserveAspectRatio="none" role="button" tabIndex={0} aria-label="Open the chart" onClick={onOpen} onKeyDown={(e) => (e.key === "Enter" || e.key === " ") && (e.preventDefault(), onOpen())}>
        {[0.25, 0.5, 0.75].map((f) => (
          <line key={f} x1="0" x2={W} y1={H * f} y2={H * f} className="rule" />
        ))}
        {lines.map(({ p, v }) => {
          const d = curve(v.map(at));
          const on = hot === p.id;
          return (
            <g key={p.id} className={hot ? (on ? "on" : "off") : ""} onMouseEnter={() => onHot(p.id)} onMouseLeave={() => onHot(null)}>
              {on && <path d={`${d} L${W},${H} L0,${H} Z`} fill={colorOf(p.id)} className="fill" />}
              <path d={d} stroke={colorOf(p.id)} className="line" />
              <path d={d} className="hit" />
            </g>
          );
        })}
      </svg>
      <p className="axis">
        <span>{axis.format(Date.now() - (n - 1) * 864e5)}</span>
        <span>Today</span>
      </p>
    </div>
  );
}

/** One project under the chart: its colour, its name and how much was saved this week. */
function ProjectRow({ project: p, hot, onHot }: { project: Project; hot: string | null; onHot: (id: string | null) => void }) {
  const week = p.bars.slice(-7).reduce((a, b) => a + b, 0);
  const days = daysAgo(p.last_at);
  return (
    <li className={hot && hot !== p.id ? "off" : ""} onMouseEnter={() => onHot(p.id)} onMouseLeave={() => onHot(null)}>
      <Link href={`/project?id=${p.id}`} className="proj" title={p.stands || p.latest || ""}>
        <span className="dot" style={{ background: colorOf(p.id) }} />
        <span className="name">{p.label}</span>
        <span className="n">{week > 0 ? <><b>{week}</b> this week</> : days === 1 ? "yesterday" : `${days}d ago`}</span>
      </Link>
    </li>
  );
}

/** A summary being written: what it is doing now, the steps already done, and where the text will land. */
function Writing({ total, lines }: { total: number; lines: string[] }) {
  const steps = [`Reading ${plural(total, "memory")}`, "Working out what changed", "Writing the summary"];
  const [at, setAt] = useState(0);
  useEffect(() => {
    const timers = [setTimeout(() => setAt(1), 2200), setTimeout(() => setAt(2), 5200)];
    return () => timers.forEach(clearTimeout);
  }, []);
  return (
    <div className="writing" role="status">
      {steps.slice(0, at + 1).map((text, i) => (
        <p key={text} className={`step${i < at ? " was" : ""}`}>
          {i === at && <span className="pulse" />}
          {text}
        </p>
      ))}
      {lines.map((width, i) => (
        <div key={i} className="skel" style={{ width, animationDelay: `${i * 0.12}s` }} />
      ))}
    </div>
  );
}

/** What the panel opens on: the one thing to know, what needs doing, what moved, and the projects. */
function Glance() {
  const { home, period, setPeriod, briefs, loadBrief, setReading } = useStore();
  const [plans, setPlans] = useState(false);
  const [hot, setHot] = useState<string | null>(null);
  // The big chart is a step in the browser's history, so Back closes it.
  const [chart, setChart] = useBack("chart");
  const big = chart !== null;
  const setBig = useCallback((on: boolean) => setChart(on ? "1" : null), [setChart]);
  const shut = useCallback(() => setBig(false), [setBig]);
  const heat = (id: string | null) => {
    setHot(id);
    graph.hover(id);
  };
  const [projects, setProjects] = useState(false);
  if (!home) return null;
  const slot = briefs[period];
  const data = slot?.data;
  const total = home.periods.find((p) => p.key === period)?.memories ?? 0;
  const track = [...home.track.filter((t) => t.overdue), ...home.track.filter((t) => !t.overdue)];
  const late = home.track.filter((t) => t.overdue).length;
  return (
    <div className="glance">
      <p className="range">
        <select value={period} aria-label="Period" onChange={(e) => setPeriod(e.target.value)}>
          {PERIODS.map(([key, label]) => (
            <option key={key} value={key}>
              {label}
            </option>
          ))}
        </select>
        <span>{plural(total, "memory")}</span>
        {slot?.stale && (
          <button type="button" className="redo" onClick={() => loadBrief(period, true)}>
            Changed since · Rewrite
          </button>
        )}
      </p>
      {total === 0 && <p className="headline quiet">Nothing was saved in this stretch.</p>}
      {slot?.loading && <Writing total={total} lines={["100%", "92%", "64%"]} />}
      {slot?.error && <p className="error">{slot.error}</p>}
      {data && (
        <p className="headline" onMouseEnter={() => graph.lit(touched(data))} onMouseLeave={() => graph.lit(null)}>
          {data.summary}{" "}
          <button type="button" onClick={() => setReading(true)}>
            Full page
          </button>
        </p>
      )}

      {track.length > 0 && (
        <section className="rail">
          <h2>
            Needs you
            {late > 0 && <em>{late} overdue</em>}
          </h2>
          <ul className="plans">
            {(plans ? track : track.slice(0, 3)).map((t) => (
              <PlanRow key={t.id} plan={t} />
            ))}
          </ul>
          {track.length > 3 && (
            <button type="button" className="more" onClick={() => setPlans(!plans)}>
              {plans ? "Fewer" : `All ${track.length}`}
            </button>
          )}
        </section>
      )}

      <section>
        <h2>
          Projects
        </h2>
        <Trend projects={home.projects.slice(0, 6)} hot={hot} onHot={heat} onOpen={() => setBig(true)} />
        {big && <TrendWindow onClose={shut} />}
        <ul className="projs">
          {(projects ? home.projects : home.projects.slice(0, 6)).map((p) => (
            <ProjectRow key={p.id} project={p} hot={hot} onHot={heat} />
          ))}
        </ul>
        {home.projects.length > 6 && (
          <button type="button" className="more" onClick={() => setProjects(!projects)}>
            {projects ? "Fewer" : `All ${home.projects.length}`}
          </button>
        )}
      </section>
    </div>
  );
}

export function Briefing() {
  const { home, failed, period, setPeriod, briefs, loadBrief, seen } = useStore();
  const slot = briefs[period];
  const total = home?.periods.find((p) => p.key === period)?.memories ?? 0;

  useEffect(() => {
    if (home?.available && total > 0) loadBrief(period);
  }, [home, period, total, loadBrief]);

  if (failed) return <p className="error pad">{failed}</p>;
  if (!home)
    return (
      <div className="pad">
        <div className="skel" style={{ width: "34%" }} />
        <div className="skel" />
        <div className="skel" style={{ width: "82%" }} />
      </div>
    );

  const from = home.periods.find((p) => p.key === period)?.from;
  const range =
    period === "today" ? longDate.format(new Date()) : period === "yesterday" ? longDate.format(new Date(Date.now() - 864e5)) : from ? `${when(from)} to now` : "";
  const data = slot?.data;
  const subjects = data ? new Set(data.entries.map((e) => e.subject?.id).filter(Boolean)).size : 0;

  return (
    <div className="briefing">
      <Glance />
      <div className="periods" role="tablist" aria-label="Period">
        {PERIODS.map(([key, label]) => {
          const count = home.periods.find((p) => p.key === key)?.memories ?? 0;
          return (
            <button key={key} type="button" role="tab" aria-selected={period === key} className={period === key ? "on" : ""} onClick={() => setPeriod(key)}>
              {label}
              <span>{count}</span>
            </button>
          );
        })}
      </div>
      <div className="column">
        <p className="range">
          <b>{range}</b>
          <span>
            {plural(total, "memory")}
            {subjects > 0 && ` · ${plural(subjects, "subject")}`}
            {data?.written_at && ` · written ${ago(data.written_at)}`}
          </span>
          {slot?.stale && (
            <button type="button" className="redo" onClick={() => loadBrief(period, true)}>
              Changed since · Rewrite
            </button>
          )}
        </p>
        {total === 0 && <p className="lead quiet">Nothing was saved in this stretch.</p>}
        {total > 0 && !home.available && <p className="lead quiet">Summaries aren&apos;t set up on this server.</p>}
        {slot?.error && (
          <p className="error">
            {slot.error}{" "}
            <button type="button" onClick={() => loadBrief(period)}>
              Try again
            </button>
          </p>
        )}
        {slot?.loading && <Writing total={total} lines={["100%", "96%", "70%"]} />}
        {data && (
          <>
            <Written key={period} className="lead" text={data.summary} fresh={Boolean(slot?.fresh)} onDone={() => seen(period)} />
            {!slot?.fresh && (
              <>
                <Topics projects={home.projects} />
                <h2>{period === "7d" || period === "30d" ? "Main changes" : "What changed"}</h2>
                <ol className="feed">
                  {data.entries.map((e, i) => (
                    <EntryRow key={`${period}-${i}`} entry={e} />
                  ))}
                </ol>
              </>
            )}
          </>
        )}
      </div>
    </div>
  );
}
