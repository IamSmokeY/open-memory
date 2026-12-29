"use client";

import Link from "next/link";
import { usePathname, useSearchParams } from "next/navigation";
import { Suspense, useState } from "react";
import type { Plan } from "@/lib/api";
import { colorOf, daysAgo, dueParts, shift } from "@/lib/format";
import { graph } from "@/lib/graph";
import { useStore } from "@/lib/store";

export function Bars({ counts, color }: { counts: number[]; color: string }) {
  const top = Math.max(1, ...counts);
  return (
    <span className="bars" aria-hidden="true">
      {counts.map((n, i) => (
        <i key={i} className={n ? "" : "z"} style={n ? { height: `${Math.max(18, (n / top) * 100)}%`, background: color } : undefined} />
      ))}
    </span>
  );
}

export function PlanRow({ plan }: { plan: Plan }) {
  const { planAction, pick, setPick, home } = useStore();
  const due = dueParts(plan.due);
  const picked = pick?.id === plan.id;
  // The person's own date, as the server worked it out from their time zone, not the UTC date.
  const today = home?.today ?? new Date().toLocaleDateString("en-CA");
  return (
    <li onMouseEnter={() => graph.hover(plan.id)} onMouseLeave={() => graph.hover(null)} className={`plan${plan.overdue ? " late" : ""}${picked ? " picked" : ""}`}>
      <button type="button" className="tick" aria-label={`Mark done: ${plan.label}`} onClick={() => planAction(plan.id, { status: "done" })} />
      <button type="button" className="what" onClick={() => setPick(picked ? null : { kind: "memory", id: plan.id, label: plan.label })}>
        <span className="label">{plan.label}</span>
        <span className="meta">
          <b>{plan.overdue ? `${due.date} · overdue` : `${due.weekday} ${due.date}`}</b>
          {plan.about[0] ? ` · ${plan.about[0].label}` : ""}
        </span>
      </button>
      <span className="acts">
        <button type="button" title="Move to tomorrow" onClick={() => planAction(plan.id, { due: shift(today, 1) })}>
          Tomorrow
        </button>
        <button type="button" title="Move a week on" onClick={() => planAction(plan.id, { due: shift(today, 7) })}>
          +1 week
        </button>
        <button type="button" title="Drop this plan" onClick={() => planAction(plan.id, { status: "dropped" })}>
          Drop
        </button>
      </span>
    </li>
  );
}

export function Rail() {
  const { home } = useStore();
  const [all, setAll] = useState(false);
  if (!home) return <div className="skel" style={{ margin: 24, width: "60%" }} />;
  const late = home.track.filter((t) => t.overdue);
  const soon = home.track.filter((t) => !t.overdue);
  const rows = all ? home.track : [...late, ...soon].slice(0, 6);
  return (
    <>
      <section>
        <h2>Don&apos;t lose track</h2>
        <p className="counts">
          {late.length > 0 && <b className="late">{late.length} overdue</b>}
          {late.length > 0 && soon.length > 0 && " · "}
          {soon.length > 0 && `${soon.length} this week`}
          {home.track.length === 0 && "Nothing has a date this week."}
        </p>
        <ul className="plans">
          {rows.map((t) => (
            <PlanRow key={t.id} plan={t} />
          ))}
        </ul>
        {home.track.length > 6 && (
          <button type="button" className="more" onClick={() => setAll(!all)}>
            {all ? "Fewer" : `All ${home.track.length}`}
          </button>
        )}
      </section>
    </>
  );
}
