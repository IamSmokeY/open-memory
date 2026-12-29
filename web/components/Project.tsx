"use client";

import Link from "next/link";
import { useSearchParams } from "next/navigation";
import { useEffect, useRef, useState } from "react";
import { type Report, type Subject, TZ, api } from "@/lib/api";
import { ago, appOf, colorOf, plural, when } from "@/lib/format";
import { useStore } from "@/lib/store";
import { Written } from "./Briefing";
import { Bars } from "./Rail";

export function ProjectPage() {
  const id = useSearchParams().get("id") || "";
  const { home, version, setPick, pick } = useStore();
  const [subject, setSubject] = useState<Subject | null>(null);
  const [report, setReport] = useState<(Report & { fresh?: boolean }) | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [copied, setCopied] = useState(false);
  const [stale, setStale] = useState(false);
  const showing = useRef(id);

  useEffect(() => {
    let live = true;
    showing.current = ""; // a report still on its way for the last project is not this one's
    setSubject(null);
    setReport(null);
    setError(null);
    setStale(false);
    api<Subject>(`/api/subject/${encodeURIComponent(id)}?tz=${encodeURIComponent(TZ)}`)
      .then((s) => {
        if (!live) return;
        setSubject(s);
        setPick({ kind: "subject", id: s.id, label: s.label });
      })
      .catch((exc) => live && setError(exc.message));
    return () => {
      live = false;
      setPick(null);
    };
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [id]);

  // Written once when the page opens; after a change it is kept and marked, not rewritten.
  const write = () => {
    setStale(false);
    setReport(null);
    const asked = id; // a report that lands after the page moved to another project is not this one's
    showing.current = id;
    api<Report>("/api/report", { subject: id, tz: TZ })
      .then((r) => showing.current === asked && setReport({ ...r, stands: r.stands ?? "", open: r.open ?? [], decided: r.decided ?? [], timeline: r.timeline ?? [], fresh: !r.kept }))
      .catch((exc) => showing.current === asked && setError(exc.message));
  };
  useEffect(() => {
    if (home?.available && subject?.id === id && subject.memories > 0 && !report) write();
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [home?.available, subject?.id]);

  useEffect(() => {
    if (!version || !subject) return;
    setStale(true);
    const asked = id;
    showing.current = id;
    api<Subject>(`/api/subject/${encodeURIComponent(id)}?tz=${encodeURIComponent(TZ)}`)
      .then((s) => showing.current === asked && setSubject(s))
      .catch(() => {});
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [version]);

  if (error) return <p className="error pad">{error}</p>;
  if (!subject)
    return (
      <div className="pad">
        <div className="skel" style={{ width: "30%" }} />
        <div className="skel" />
      </div>
    );

  const color = colorOf(subject.id);
  const top = Math.max(1, ...subject.saved_by.map((a) => a.memories));
  const copy = async () => {
    const text = [subject.label, report?.stands, report?.open.length ? `Still open:\n${report.open.map((o) => `- ${o.text}`).join("\n")}` : ""].filter(Boolean).join("\n\n");
    await navigator.clipboard
      .writeText(text)
      .then(() => setCopied(true))
      .catch(() => {});
  };

  return (
    <div className="project">
      <div className="column">
        <Link className="back" href="/">
          ‹ Summary
        </Link>
        <p className="kind">
          <span className="dot" style={{ background: color }} />
          {subject.type}
        </p>
        <h1>{subject.label}</h1>
        <p className="range">
          <span>
            {plural(subject.memories, "memory")}
            {subject.last_at && ` · last ${when(subject.last_at)}`}
            {report?.written_at && ` · written ${ago(report.written_at)}`}
          </span>
          {stale && report && (
            <button type="button" className="redo" onClick={write}>
              Changed since · Rewrite
            </button>
          )}
        </p>
        {!report && home?.available && subject.memories > 0 && (
          <>
            <p className="step">
              <span className="pulse" />
              Reading {plural(subject.memories, "memory")}
            </p>
            <div className="skel" />
            <div className="skel" style={{ width: "88%" }} />
          </>
        )}
        {!report && !home?.available && subject.summary && <p className="lead">{subject.summary}</p>}
        {report && (
          <>
            <Written className="lead" text={report.stands} fresh={Boolean(report.fresh)} onDone={() => setReport((r) => (r ? { ...r, fresh: false } : r))} />
            <div className="acts">
              <button type="button" onClick={copy}>
                {copied ? "Copied" : "Copy context"}
              </button>
              {pick?.id !== subject.id && (
                <button type="button" onClick={() => setPick({ kind: "subject", id: subject.id, label: subject.label })}>
                  Ask about this
                </button>
              )}
            </div>
            {report.open.length > 0 && (
              <section>
                <h2>Still open</h2>
                <ul className="rows">
                  {report.open.map((o, i) => (
                    <li key={i}>
                      <span className="b">{o.text}</span>
                    </li>
                  ))}
                </ul>
              </section>
            )}
            {report.decided.length > 0 && (
              <section>
                <h2>Decided</h2>
                <ul className="rows">
                  {report.decided.map((d, i) => (
                    <li key={i}>
                      <span className="d">{d.date}</span>
                      <span className="b">
                        {d.text}
                        {d.why && <small>{d.why}</small>}
                      </span>
                    </li>
                  ))}
                </ul>
              </section>
            )}
            {report.timeline.length > 0 && (
              <section>
                <h2>How it got here</h2>
                <ul className="rows">
                  {report.timeline.map((t, i) => (
                    <li key={i}>
                      <span className="d">{t.date}</span>
                      <span className="b">{t.text}</span>
                    </li>
                  ))}
                </ul>
              </section>
            )}
          </>
        )}
        <section>
          <h2>Saved about it</h2>
          <ol className="sources flat">
            {subject.recent.slice(0, 14).map((s) => (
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
        </section>
      </div>
      <aside className="facts">
        <section>
          <h2>Activity</h2>
          <div className="tall">
            <Bars counts={subject.bars} color={color} />
          </div>
          <p className="note">Last 14 days</p>
        </section>
        <section>
          <h2>Saved by</h2>
          {subject.saved_by.map((a) => (
            <p key={a.app} className="meter">
              <span>{a.app}</span>
              <i>
                <b style={{ width: `${(a.memories / top) * 100}%` }} />
              </i>
              <em>{a.memories}</em>
            </p>
          ))}
        </section>
        {[
          ["People", subject.people],
          ["Connected to", subject.connected],
        ].map(([title, list]) =>
          (list as Subject["people"]).length ? (
            <section key={title as string}>
              <h2>{title as string}</h2>
              <p className="chips">
                {(list as Subject["people"]).map((p) => (
                  <Link key={p.id} href={`/project?id=${p.id}`}>
                    {p.label}
                  </Link>
                ))}
              </p>
            </section>
          ) : null,
        )}
      </aside>
    </div>
  );
}
