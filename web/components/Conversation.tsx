"use client";

import { useEffect, useRef, useState, useMemo } from "react";
import { useRouter } from "next/navigation";
import { type Show, type Source, api } from "@/lib/api";
import { appOf, colorOf, plural, when } from "@/lib/format";
import { graph } from "@/lib/graph";
import { type Turn, useStore } from "@/lib/store";

/** A pasted or chosen picture, made small enough to send: at most 1568px on its long side, as JPEG. */
async function shrink(file: File): Promise<string> {
  const bitmap = await createImageBitmap(file);
  const scale = Math.min(1, 1568 / Math.max(bitmap.width, bitmap.height));
  const canvas = document.createElement("canvas");
  canvas.width = Math.round(bitmap.width * scale);
  canvas.height = Math.round(bitmap.height * scale);
  const ctx = canvas.getContext("2d");
  if (!ctx) throw new Error("no canvas");
  ctx.fillStyle = "#fff"; // a transparent screenshot would turn black as JPEG
  ctx.fillRect(0, 0, canvas.width, canvas.height);
  ctx.drawImage(bitmap, 0, 0, canvas.width, canvas.height);
  return canvas.toDataURL("image/jpeg", 0.85);
}

type Found = { id: string; kind: string; type: string; label: string };

const DONE: Record<string, string> = {
  saved: "Saved",
  changed: "Updated",
  done: "Marked done",
  dropped: "Dropped",
  reopened: "Reopened",
  moved: "Moved",
  removed: "Hidden",
  edited: "Edited",
  linked: "Linked",
  renamed: "Renamed",
  merged: "Merged",
  attached: "Attached",
  respelled: "Fixed spelling",
  versioned: "Made history",
  squashed: "Squashed into",
  deleted: "Deleted",
};

/** The reply, with each [n] turned into a small numbered mark for the memory it came from. */
function Reply({ turn }: { turn: Turn }) {
  // Marks go after the punctuation they sit beside, so a full stop never starts a line.
  const text = (turn.busy ? turn.text.replace(/\[[\d,\s]*$/, "") : turn.text).replace(/\s*((?:\[\d+\])+)([.,;:!?])/g, "$2$1");
  const marks = (line: string, at0: number) =>
    line.split(/(\[\d+\])/).map((part, i) => {
      const cite = /^\[(\d+)\]$/.exec(part);
      if (!cite)
        return part.split(/(https?:\/\/[^\s)]+[^\s).,;:!?])/).map((bit, k) =>
          /^https?:\/\//.test(bit) ? (
            <a key={`${at0}-${i}-${k}`} href={bit} target="_blank" rel="noreferrer noopener">
              {bit.replace(/^https?:\/\/(www\.)?/, "")}
            </a>
          ) : (
            bit
          ),
        );
      const at = turn.sources.findIndex((s) => s.n === Number(cite[1]));
      if (at < 0) return null;
      const source = turn.sources[at];
      return (
        <button key={`${at0}-${i}`} type="button" className="cite" title={source.label} onMouseEnter={() => graph.hover(source.id)} onMouseLeave={() => graph.hover(null)} onClick={() => graph.select(source.id)}>
          {at + 1}
        </button>
      );
    });
  // Lines that start with "- " are a list; a line ending in a colon heads the lines under it.
  const blocks: { list: boolean; lines: string[] }[] = [];
  for (const line of text.split("\n")) {
    const item = /^\s*[-•]\s+/.test(line);
    const last = blocks[blocks.length - 1];
    if (item && last?.list) last.lines.push(line.replace(/^\s*[-•]\s+/, ""));
    else if (item) blocks.push({ list: true, lines: [line.replace(/^\s*[-•]\s+/, "")] });
    else if (line.trim()) blocks.push({ list: false, lines: [line] });
  }
  return (
    <div className="reply">
      {blocks.map((b, i) =>
        b.list ? (
          <ul key={i}>
            {b.lines.map((line, j) => (
              <li key={j}>{marks(line, j)}</li>
            ))}
          </ul>
        ) : (
          <p key={i} className={/:\s*$/.test(b.lines[0]) && blocks[i + 1]?.list && i > 0 ? "head" : undefined}>
            {marks(b.lines[0], i)}
          </p>
        ),
      )}
      {turn.busy && turn.text && <span className="caret" />}
    </div>
  );
}

const round = (n: number) => (Math.abs(n) >= 1000 ? n.toLocaleString(undefined, { maximumFractionDigits: 0 }) : n.toLocaleString(undefined, { maximumFractionDigits: 2 }));

function Chart({ block }: { block: Extract<Show, { kind: "chart" }> }) {
  const values = block.points.map((p) => p.value);
  const top = Math.max(...values, 0) || 1;
  const low = Math.min(...values, 0);
  if (block.style === "bar")
    return (
      <div className="hbars">
        {block.points.map((p, i) => (
          <div key={i} className="bar-row">
            <span className="bar-label">{p.label}</span>
            <span className="bar-track">
              <span style={{ width: `${Math.max(1.5, (Math.max(p.value, 0) / top) * 100)}%` }} />
            </span>
            <span className="bar-value">{round(p.value)}</span>
          </div>
        ))}
      </div>
    );
  const W = 520, H = 130, pad = 6;
  const x = (i: number) => pad + (i * (W - pad * 2)) / (block.points.length - 1);
  const y = (v: number) => H - pad - ((v - low) / (top - low || 1)) * (H - pad * 2);
  const line = block.points.map((p, i) => `${i ? "L" : "M"}${x(i).toFixed(1)} ${y(p.value).toFixed(1)}`).join(" ");
  const first = block.points[0], last = block.points[block.points.length - 1];
  return (
    <div className="line">
      <svg viewBox={`0 0 ${W} ${H}`} preserveAspectRatio="none" role="img" aria-label={block.title}>
        <path d={`${line} L${x(block.points.length - 1)} ${H - pad} L${x(0)} ${H - pad} Z`} className="area" />
        <path d={line} className="stroke" vectorEffect="non-scaling-stroke" />
      </svg>
      {block.points.map((p, i) => (
        <span key={i} className="pt" style={{ left: `${(x(i) / W) * 100}%`, top: `${(y(p.value) / H) * 130}px` }} title={`${p.label}: ${round(p.value)}`} />
      ))}
      <div className="ends">
        <span>
          {first.label} · <b>{round(first.value)}</b>
        </span>
        <span>
          {last.label} · <b>{round(last.value)}</b>
        </span>
      </div>
    </div>
  );
}

/** Something the reply put on screen: a chart, choices to press, a picture or links. */
function Shown({ block, live, waiting, say }: { block: Show; live: boolean; waiting: boolean; say: (text: string) => void }) {
  const [picked, setPicked] = useState<number | null>(null);
  const [other, setOther] = useState("");
  if (block.kind === "chart")
    return (
      <figure className="shown">
        <figcaption>
          {block.title}
          {block.unit && <small>{block.unit}</small>}
        </figcaption>
        <Chart block={block} />
      </figure>
    );
  if (block.kind === "choices") {
    const quiz = block.answer !== null;
    return (
      <div className="shown">
        <p className="ask">{block.title}</p>
        <div className="choices">
          {block.options.map((option, i) => {
            const state = picked === null ? "" : quiz && i + 1 === block.answer ? " right" : i === picked ? (quiz ? " wrong" : " on") : " off";
            return (
              <button
                key={i}
                type="button"
                className={`choice${state}`}
                disabled={picked !== null || (!quiz && !live)}
                onClick={() => {
                  setPicked(i);
                  if (!quiz) say(option);
                }}
              >
                <span>{String.fromCharCode(65 + i)}</span>
                {option}
              </button>
            );
          })}
          {!quiz && (picked === null || picked === -1) && (
            <form
              className={`choice other${picked === -1 ? " on" : ""}`}
              onSubmit={(e) => {
                e.preventDefault();
                if (!other.trim() || !live || picked !== null) return;
                setPicked(-1);
                say(other.trim());
              }}
            >
              <span>{String.fromCharCode(65 + block.options.length)}</span>
              <input value={other} onChange={(e) => setOther(e.target.value)} placeholder="Something else" disabled={!live || picked !== null} maxLength={400} aria-label="Another answer" />
              {other.trim() && picked === null && <button type="submit">Send</button>}
            </form>
          )}
        </div>
        {!quiz && picked !== null && waiting && <p className="held">Sends when this finishes</p>}
      </div>
    );
  }
  if (block.kind === "image")
    return (
      <figure className="shown">
        {/* A picture the page isn't allowed to load leaves its link, which still opens it. */}
        <img src={block.url} alt="" referrerPolicy="no-referrer" loading="lazy" onError={(e) => (e.currentTarget.hidden = true)} />
        <figcaption>
          <a href={block.url} target="_blank" rel="noreferrer noopener">
            {block.title || "Open the picture"}
          </a>
        </figcaption>
      </figure>
    );
  return (
    <div className="shown links">
      {block.items.map((item) => (
        <a key={item.url} href={item.url} target="_blank" rel="noreferrer noopener">
          <b>{item.title}</b>
          <small>{item.url.replace(/^https?:\/\/(www\.)?/, "").replace(/\/$/, "")}</small>
        </a>
      ))}
    </div>
  );
}

function Sources({ sources, read }: { sources: Source[]; read: number }) {
  const [open, setOpen] = useState(false);
  if (!sources.length) return null;
  return (
    <div className="cited">
      <button type="button" className="count" aria-expanded={open} onClick={() => setOpen(!open)}>
        {plural(sources.length, "memory")} used, of {read} read
      </button>
      {open && (
        <ol>
          {sources.map((s) => (
            <li key={s.id}>
              <button type="button" onMouseEnter={() => graph.hover(s.id)} onMouseLeave={() => graph.hover(null)} onClick={() => graph.select(s.id)}>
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
  );
}

/** What a reply changed. A few are listed; many are counted by kind, and a kind opens to its list. */
function Receipts({ turn }: { turn: Turn }) {
  const { undo } = useStore();
  const [open, setOpen] = useState<string | null>(null);
  const many = turn.changes.length > 4;
  const kinds = [...new Set(turn.changes.map((c) => c.kind))];
  const count = (kind: string) => turn.changes.filter((c) => c.kind === kind).length;
  const listed = many ? turn.changes.filter((c) => c.kind === open) : turn.changes;
  return (
    <>
      {many && (
        <div className="tally">
          <span className="mark">✓</span>
          <b>{turn.changes.length} changes</b>
          {kinds.map((kind) => (
            <button key={kind} type="button" className={open === kind ? "on" : ""} aria-expanded={open === kind} onClick={() => setOpen(open === kind ? null : kind)}>
              {count(kind)} {(DONE[kind] || "Changed").toLowerCase()}
            </button>
          ))}
        </div>
      )}
      {listed.map((c, i) => (
        <div key={i} className={`receipt${c.undone ? " undone" : ""}`}>
          <span className="mark">{c.undone ? "↺" : "✓"}</span>
          <span className="body">
            <b>{c.undone ? "Taken back" : DONE[c.kind] || "Changed"}</b> {c.label}
            {c.kind === "renamed" && c.before && !c.undone && (
              <small>
                <s>{c.before}</s>
              </small>
            )}
            {c.kind === "moved" && c.to && !c.undone && (
              <small>
                {c.before ? <s>{c.before.slice(0, 10)}</s> : null} → {c.to}
              </small>
            )}
          </span>
          {!c.undone && c.kind !== "merged" && c.kind !== "deleted" && (
            <button type="button" onClick={() => undo(turn.id, c)}>
              Undo
            </button>
          )}
        </div>
      ))}
    </>
  );
}

function TurnView({ turn, last }: { turn: Turn; last: boolean }) {
  const { undo, say } = useStore();
  const step = turn.steps[turn.steps.length - 1];
  return (
    <div className="turn">
      <div className="said">
        {turn.about && <span className="about">↗ {turn.about}</span>}
        {turn.images?.length ? (
          <span className="pics">
            {turn.images.map((src, i) => (
              <img key={i} src={src} alt="" />
            ))}
          </span>
        ) : null}
        {turn.said}
      </div>
      {turn.stages && turn.busy && <p className="dreaming">Dreaming</p>}
      {turn.stages && turn.busy && (
        <ol className="stages">
          {turn.stages.titles.map((title, i) => {
            const { at, note, changed } = turn.stages!;
            return (
              <li key={title} className={i < at ? "was" : i === at ? "now" : "next"}>
                <span className="dot">{i < at ? "✓" : i === at ? <span className="pulse" /> : ""}</span>
                <span className="what">
                  {title}
                  {i === at && note && <small>{note}</small>}
                </span>
                {changed[i] > 0 && <span className="n">{changed[i]} changed</span>}
              </li>
            );
          })}
        </ol>
      )}
      {turn.busy && !turn.text && !turn.stages && (
        <div className="trace">
          {turn.steps.slice(0, -1).map((s, i) => (
            <p key={i} className="step was">
              {s}
            </p>
          ))}
          <p className="step">
            <span className="pulse" />
            {step || "Thinking"}
          </p>
          {turn.seen.length > 0 && (
            <ul className="seen">
              {turn.seen.map((m) => (
                <li key={m.id}>{m.label}</li>
              ))}
            </ul>
          )}
        </div>
      )}
      <Receipts turn={turn} />
      {turn.text && <Reply turn={turn} />}
      {turn.shows.map((block, i) => (
        <Shown key={i} block={block} live={last} waiting={turn.busy} say={say} />
      ))}
      {turn.busy && turn.text && step && !turn.stages && (
        <p className="step still">
          <span className="pulse" />
          {step}
        </p>
      )}
      {turn.error && <p className="error">{turn.error}</p>}
      {!turn.busy && <Sources sources={turn.sources} read={turn.read} />}
      {last && !turn.busy && turn.followups.length > 0 && (
        <div className="next">
          {turn.followups.map((f) => (
            <button key={f} type="button" onClick={() => say(f)}>
              {f}
            </button>
          ))}
        </div>
      )}
    </div>
  );
}

/** The agent, as a bar at the foot of the graph: type to ask or to change something, and the
 * conversation opens above it. Whatever is open in the graph, or picked on the panel, is what "this" means. */
export function Agent() {
  const { turns, say, busy, clear, pick, setPick, home } = useStore();
  const [draft, setDraft] = useState("");
  const [pics, setPics] = useState<string[]>([]);
  const [open, setOpen] = useState(false);
  const [focused, setFocused] = useState(false);
  const [tooLong, setTooLong] = useState(false);
  useEffect(() => {
    if (draft.trim().length <= 500) setTooLong(false);
  }, [draft]);
  const [round, setRound] = useState(0);
  // Typing also looks things up by name: the matches sit above the bar, to open without asking anything.
  const [found, setFound] = useState<Found[]>([]);
  const [at, setAt] = useState(-1);
  // Whole runs the agent knows by name: typing a slash lists them.
  const [skills, setSkills] = useState<{ name: string; title: string; about: string }[]>([]);
  useEffect(() => {
    api<{ skills: { name: string; title: string; about: string }[] }>("/api/skills")
      .then((out) => setSkills(out.skills))
      .catch(() => {});
  }, []);
  const router = useRouter();
  const chooser = useRef<HTMLInputElement>(null);
  const scroller = useRef<HTMLDivElement>(null);
  const box = useRef<HTMLTextAreaElement>(null);

  useEffect(() => {
    const el = scroller.current;
    if (el) el.scrollTop = el.scrollHeight;
  }, [turns, open]);
  useEffect(() => {
    const key = (e: KeyboardEvent) => {
      if ((e.key === "k" && (e.metaKey || e.ctrlKey)) || (e.key === "/" && !/INPUT|TEXTAREA/.test((e.target as HTMLElement).tagName))) {
        e.preventDefault();
        box.current?.focus();
      }
    };
    window.addEventListener("keydown", key);
    return () => window.removeEventListener("keydown", key);
  }, []);
  useEffect(() => {
    const q = draft.trim();
    setAt(-1);
    // A name or a couple of words is a lookup; a sentence is something said to the agent.
    if (q.startsWith("/")) return setFound([]);
    if (q.length < 2 || q.length > 40 || q.split(/\s+/).length > 3 || /[,.?!\n]/.test(q)) return setFound([]);
    let live = true;
    const timer = setTimeout(() => {
      api<{ nodes: Found[] }>(`/api/search?q=${encodeURIComponent(q)}`)
        .then((out) => live && setFound(out.nodes.slice(0, 6)))
        .catch(() => {});
    }, 140);
    return () => {
      live = false;
      clearTimeout(timer);
    };
  }, [draft]);
  const choose = (n: Found) => {
    setDraft("");
    setFound([]);
    box.current?.blur();
    // A project opens in the panel; a single memory is found and opened in the graph.
    if (n.kind === "entity") router.push(`/project?id=${n.id}`);
    else graph.select(n.id);
  };

  // Something picked on the panel is waiting to be asked about; a click in the graph keeps the keys there.
  useEffect(() => {
    if (pick && pick.from !== "graph") box.current?.focus();
  }, [pick]);
  useEffect(() => {
    if (!open) return;
    const key = (e: KeyboardEvent) => e.key === "Escape" && setOpen(false);
    window.addEventListener("keydown", key);
    return () => window.removeEventListener("keydown", key);
  }, [open]);
  // Shutting the conversation lets go of what the last reply lit in the graph.
  useEffect(() => {
    if (!open && !busy) graph.seek(null);
  }, [open, busy]);

  // A reply that started without the bar, such as a dream joined after a reload, opens the conversation too.
  // A long run in stages steps out of the way of the graph: it shrinks to one line over the bar while it works.
  const count = turns.length;
  const staged = turns[count - 1]?.stages ? turns[count - 1] : null;
  const working = Boolean(staged?.busy);
  useEffect(() => {
    if (count) setOpen(!working);
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [count, working]);

  const ask = (text: string, images: string[] = []) => {
    if (busy) return;
    if (text.trim() !== "/dream") setOpen(true);
    say(text, images);
  };
  const loading = useRef(0); // pictures still being made smaller: sending waits for them
  const send = () => {
    if (busy || loading.current || (!draft.trim() && !pics.length)) return;
    if (draft.trim().length > 500) return setTooLong(true); // kept in the box, not sent and lost
    ask(draft, pics);
    setDraft("");
    setPics([]);
  };
  const attach = (files: Iterable<File>) => {
    for (const file of files) {
      if (!file.type.startsWith("image/")) continue;
      loading.current++;
      shrink(file)
        .then((url) => setPics((all) => (all.length < 4 ? [...all, url] : all)))
        .catch(() => {})
        .finally(() => void loading.current--);
    }
  };

  // A different three each time the bar is opened, drawn from what is actually saved.
  const starters = useMemo(() => {
    if (pick)
      return pick.kind === "subject"
        ? [`Where does ${pick.label} stand?`, "What is still open here?", "What changed here this week?"]
        : ["Tell me more about this", "This is done", "Move this to next week"];
    const any = <T,>(list: T[]) => list[Math.floor(Math.random() * list.length)];
    const names = (home?.projects ?? []).slice(0, 8).map((p) => p.label);
    const late = home?.track.some((t) => t.overdue);
    const about = names.length
      ? any([`Where does ${any(names)} stand?`, `What changed in ${any(names)} this week?`, `What is still open in ${any(names)}?`, `What did I decide about ${any(names)}?`])
      : "What did I decide recently?";
    const plans = any([late ? "Which overdue plans still matter?" : "What is coming up this week?", "What is due?", "Which plans have no date?", "What did I finish recently?"]);
    const wide = any([
      "What changed across my projects?",
      "What did I decide recently?",
      "Who have I been in touch with lately?",
      "Ask me what is missing",
      "What is left on its own?",
      "What was I doing a month ago?",
    ]);
    return [wide, plans, about];
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [pick, home, round]);
  const thread = open && turns.length > 0;
  const hints = focused && !draft && !busy && (turns.length === 0 || !open || pick);
  const matches = focused && !busy ? found : [];
  const slash = /^\/[a-z0-9-]*$/.test(draft.trim()) && !busy && focused ? skills.filter((k) => `/${k.name}`.startsWith(draft.trim())) : [];
  const run = (name: string) => {
    setDraft("");
    ask(`/${name}`);
  };

  return (
    <aside className={`agent${thread ? " open" : ""}${busy ? " busy" : ""}`} aria-label="Agent">
      {thread && (
        <div className="thread">
          <div className="thread-head">
            <button type="button" onClick={clear} disabled={busy}>
              New
            </button>
            <button type="button" className="icon" aria-label="Hide the conversation" title="Hide" onClick={() => setOpen(false)}>
              <svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2" strokeLinecap="round" strokeLinejoin="round" aria-hidden="true">
                <path d="M6 9l6 6 6-6" />
              </svg>
            </button>
          </div>
          <div className="turns" ref={scroller}>
            {turns.map((t, i) => (
              <TurnView key={t.id} turn={t} last={i === turns.length - 1} />
            ))}
          </div>
        </div>
      )}
      {slash.length > 0 && (
        <div className="found" onMouseDown={(e) => e.preventDefault()}>
          {slash.map((k, i) => (
            <button key={k.name} type="button" className={i === Math.max(at, 0) ? "on" : undefined} onMouseEnter={() => setAt(i)} onClick={() => run(k.name)}>
              <span className="name">/{k.name}</span>
              <span className="kind plain">{k.about}</span>
            </button>
          ))}
        </div>
      )}
      {matches.length > 0 && slash.length === 0 && (
        <div className="found" onMouseDown={(e) => e.preventDefault()}>
          {matches.map((n, i) => (
            <button key={n.id} type="button" className={i === at ? "on" : undefined} onMouseEnter={() => setAt(i)} onClick={() => choose(n)}>
              <span className="dot" style={{ background: n.kind === "entity" ? colorOf(n.id) : "var(--line-strong)" }} />
              <span className="name">{n.label}</span>
              <span className="kind">{n.type}</span>
            </button>
          ))}
        </div>
      )}
      {hints && !thread && (
        <div className="next hints" onMouseDown={(e) => e.preventDefault()}>
          {starters.map((s) => (
            <button key={s} type="button" onClick={() => ask(s)}>
              {s}
            </button>
          ))}
        </div>
      )}
      {staged && !thread && (
        <button type="button" className="strip" onClick={() => setOpen(true)}>
          {staged.busy ? (
            <span className="moon" aria-hidden="true">
              <svg viewBox="0 0 24 24" width="15" height="15">
                <path d="M20 14.5A8.5 8.5 0 0 1 9.5 4a8.5 8.5 0 1 0 10.5 10.5z" fill="currentColor" />
              </svg>
              <i />
              <i />
              <i />
            </span>
          ) : (
            <span className="mark">✓</span>
          )}
          {staged.busy && <span className="tag">Dreaming</span>}
          <b>{staged.error ? "Dream stopped" : staged.busy ? staged.stages!.titles[staged.stages!.at] : "Dream finished"}</b>
          {staged.busy && staged.stages!.note && <span className="note">{staged.stages!.note}</span>}
          <span className="n">{plural(staged.changes.length, "change")}</span>
          <span className="go">{staged.busy ? "Show" : "Read the report"}</span>
        </button>
      )}
      {tooLong && (
        <p className="toolong" role="alert">
          That is {draft.trim().length} characters. A message can be 500 at most.
        </p>
      )}
      <div className="field">
        {pick && (
          <span className="attached">
            <span>↗ {pick.label}</span>
            <button type="button" aria-label="Remove" onClick={() => setPick(null)}>
              ✕
            </button>
          </span>
        )}
        {pics.length > 0 && (
          <span className="picked">
            {pics.map((src, i) => (
              <span key={i}>
                <img src={src} alt="" />
                <button type="button" aria-label="Remove picture" onClick={() => setPics(pics.filter((_, at) => at !== i))}>
                  ✕
                </button>
              </span>
            ))}
          </span>
        )}
        {turns.length > 0 && !open ? (
          <button type="button" className="clip up" aria-label="Show the conversation" title="Show the conversation" onClick={() => setOpen(true)}>
            <svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="1.8" strokeLinecap="round" strokeLinejoin="round" aria-hidden="true">
              <path d="M6 15l6-6 6 6" />
            </svg>
          </button>
        ) : (
          <span className={`spark${busy ? " on" : ""}`} aria-hidden="true" />
        )}
        <textarea
          ref={box}
          rows={1}
          value={draft}
          placeholder={pick ? "Ask about this, or say what to change" : "Search or ask, or say what to change"}
          aria-label="Message"
          onFocus={() => {
            setFocused(true);
            setRound((r) => r + 1);
          }}
          onBlur={() => setFocused(false)}
          onChange={(e) => setDraft(e.target.value)}
          onPaste={(e) => {
            const files = [...e.clipboardData.files].filter((f) => f.type.startsWith("image/"));
            if (!files.length) return;
            e.preventDefault();
            attach(files);
          }}
          onKeyDown={(e) => {
            if (slash.length && (e.key === "ArrowDown" || e.key === "ArrowUp")) {
              e.preventDefault();
              setAt((was) => (e.key === "ArrowDown" ? Math.min(slash.length - 1, Math.max(was, 0) + 1) : Math.max(0, was - 1)));
            } else if (slash.length && e.key === "Tab" && !e.shiftKey && draft !== `/${slash[Math.max(at, 0)].name}`) {
              e.preventDefault(); // Tab only fills the name in; Enter runs it
              setDraft(`/${slash[Math.max(at, 0)].name}`);
            } else if (slash.length && e.key === "Enter" && !e.shiftKey && !e.nativeEvent.isComposing) {
              e.preventDefault();
              run(slash[Math.max(at, 0)].name);
            } else if (matches.length && (e.key === "ArrowDown" || e.key === "ArrowUp")) {
              e.preventDefault();
              setAt((was) => (e.key === "ArrowDown" ? Math.min(matches.length - 1, was + 1) : Math.max(-1, was - 1)));
            } else if (e.key === "Enter" && !e.shiftKey && !e.nativeEvent.isComposing) {
              e.preventDefault();
              if (matches[at]) choose(matches[at]);
              else send();
            } else if (e.key === "Escape" && (draft || matches.length)) {
              e.stopPropagation();
              setFound([]);
              box.current?.blur();
            }
          }}
        />
        {!draft && !focused && <kbd>⌘K</kbd>}
        <button type="button" className="clip" aria-label="Attach a picture" title="Attach a picture" onClick={() => chooser.current?.click()}>
          <svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="1.8" strokeLinecap="round" strokeLinejoin="round" aria-hidden="true">
            <rect x="3" y="4" width="18" height="16" rx="3" />
            <circle cx="9" cy="10" r="1.6" />
            <path d="m21 16-5-5-8 8" />
          </svg>
        </button>
        <input
          ref={chooser}
          type="file"
          accept="image/*"
          multiple
          hidden
          onChange={(e) => {
            attach(e.target.files ?? []);
            e.target.value = "";
          }}
        />
        <button type="button" className="send" aria-label="Send" disabled={busy || (!draft.trim() && !pics.length)} onClick={send}>
          ↑
        </button>
      </div>
    </aside>
  );
}
