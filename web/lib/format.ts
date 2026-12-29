const fmt = (o: Intl.DateTimeFormatOptions) => new Intl.DateTimeFormat(undefined, o);
const clock = fmt({ hour: "2-digit", minute: "2-digit", hour12: false });
const weekday = fmt({ weekday: "short" });
const shortDate = fmt({ day: "numeric", month: "short" });
export const longDate = fmt({ weekday: "long", day: "numeric", month: "long" });

const COLORS = ["#5962d6", "#c27b28", "#0b8f7a", "#b4477f", "#5f7d2a", "#3f7fa8", "#8a5cc2", "#b0553a"];

export function colorOf(id: string) {
  let n = 0;
  for (const ch of id) n = (n * 31 + ch.charCodeAt(0)) >>> 0;
  return COLORS[n % COLORS.length];
}

const dayStart = (d: Date) => new Date(d.getFullYear(), d.getMonth(), d.getDate()).getTime();
export const daysAgo = (iso: string) => Math.round((dayStart(new Date()) - dayStart(new Date(iso))) / 864e5);

export function time(iso: string) {
  return clock.format(new Date(iso));
}

export function day(iso: string) {
  const n = daysAgo(iso);
  if (n === 0) return "Today";
  if (n === 1) return "Yesterday";
  return n < 7 ? weekday.format(new Date(iso)) : shortDate.format(new Date(iso));
}

export function when(iso: string) {
  return daysAgo(iso) === 0 ? time(iso) : `${day(iso)} ${time(iso)}`;
}

export function ago(iso: string) {
  const mins = Math.round((Date.now() - new Date(iso).getTime()) / 6e4);
  if (mins < 2) return "just now";
  if (mins < 60) return `${mins} min ago`;
  return when(iso);
}

export function dueParts(due: string) {
  const d = new Date(`${due}T12:00:00`);
  return { weekday: weekday.format(d), date: shortDate.format(d) };
}

export function shift(due: string, days: number) {
  const d = new Date(`${due}T12:00:00Z`);
  d.setUTCDate(d.getUTCDate() + days);
  return d.toISOString().slice(0, 10);
}

export const appOf = (by: string | null) => (by || "").split(" (")[0] || "Unknown";
export const plural = (n: number, word: string) => `${n} ${n === 1 ? word : word === "memory" ? "memories" : `${word}s`}`;
