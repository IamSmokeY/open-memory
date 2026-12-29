// The graph behind the panel is the original viewer in a frame. These reach into it, so that what
// is on the panel can light up, be found and be opened in the graph.

type Hooks = { omSelect?: (id: string) => void; omClose?: () => void; omConnect?: () => void; omFly?: (id: string) => void; omHover?: (id: string | null) => void; omLit?: (ids: string[] | null) => void; omBeat?: (id: string) => void; omSeek?: (ids: string[] | null) => void; omKeep?: (ids: string[]) => void };

const hooks = () => (typeof document === "undefined" ? null : (document.querySelector<HTMLIFrameElement>("iframe.graph")?.contentWindow as (Window & Hooks) | null | undefined));

let wanted: string[] | null = null;
let waiting: ReturnType<typeof setInterval> | null = null;

export const graph = {
  /** Open one memory or thing in the graph. False when the graph isn't ready. */
  select(id: string) {
    const g = hooks();
    g?.omSelect?.(id);
    return Boolean(g?.omSelect);
  },
  /** Close whatever is open in the graph. */
  close: () => hooks()?.omClose?.(),
  fly: (id: string) => hooks()?.omFly?.(id),
  /** Open the window that lists connected apps and how to connect one. */
  connect() {
    // The graph's page may still be loading when the menu is first opened.
    let tries = 0;
    const go = () => {
      const g = hooks();
      if (g?.omConnect) g.omConnect();
      else if (++tries < 40) setTimeout(go, 150);
    };
    go();
  },
  /** Light one thing and what it touches, while the pointer is on its line. */
  hover: (id: string | null) => hooks()?.omHover?.(id),
  /** Light these and dim the rest, while the pointer is on what they belong to; null lights everything again. */
  lit: (ids: string[] | null) => hooks()?.omLit?.(ids),
  /** Send a point of light to each of these and light it as it lands; null lets the whole search go. */
  seek(ids: string[] | null) {
    // The graph may still be loading, as when a page joins a run already going: what should be lit is
    // kept, and shown once the graph can.
    wanted = ids ? [...(wanted ?? []), ...ids] : null;
    const g = hooks();
    if (g?.omSeek) return g.omSeek(ids);
    if (waiting) return;
    waiting = setInterval(() => {
      const ready = hooks();
      if (!ready?.omSeek) return;
      clearInterval(waiting!);
      waiting = null;
      if (wanted?.length) ready.omSeek(wanted);
    }, 600);
    if (!ids) {
      clearInterval(waiting); // nothing to wait for
      waiting = null;
    }
  },
  /** Beat a dot that was just changed. */
  beat: (id: string) => hooks()?.omBeat?.(id),
  /** Leave only these lit, once a reply has settled on what it used. */
  keep(ids: string[]) {
    wanted = null; // the search is over: nothing waits to be lit when the graph turns up late
    hooks()?.omKeep?.(ids);
  },
};
