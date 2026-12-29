// The graph is still the original viewer. Copy it under /legacy so this app can show it in place.
import { cpSync, mkdirSync, readFileSync, rmSync, writeFileSync } from "node:fs";
import { dirname, join } from "node:path";
import { fileURLToPath } from "node:url";

const here = dirname(fileURLToPath(import.meta.url));
const from = join(here, "..", "..", "frontend");
const to = join(here, "..", "public", "legacy");

rmSync(to, { recursive: true, force: true });
mkdirSync(to, { recursive: true });
cpSync(join(from, "vendor"), join(to, "vendor"), { recursive: true });
// The install manifest and its icons are the original viewer's, served from the top of the site.
for (const name of ["manifest.webmanifest", "apple-touch-icon.png", "icon-192.png", "icon-512.png", "icon-maskable-512.png"])
  cpSync(join(from, name), join(to, "..", name));

// Inside this app the panel over the graph holds the summary, the feed and search, so the
// viewer's own top bar and feed are hidden.
const embedded = "<style>.top,.rail{display:none!important}@media (min-width:641px){aside#panel{top:0;right:0;bottom:0;width:372px;height:100%;max-height:none;border-radius:0;border-width:0 0 0 1px;box-shadow:none;padding-bottom:72px;transform:translateX(100%)}aside#panel.open{transform:none}body:has(aside#panel.open) .bottom{right:386px}body:has(aside#panel.open) .bottom .tools{margin-right:0}}#feed-summary{display:none!important}.bottom .tools{margin-right:88px}</style>";
const html = readFileSync(join(from, "index.html"), "utf8");
if (!html.includes('src="/app.js"') || !html.includes("</head>")) throw new Error("sync-graph: index.html has changed");
const page = html
  .replace('src="/app.js"', 'src="/legacy/app.js"')
  .replace("</head>", `${embedded}</head>`);
writeFileSync(join(to, "index.html"), page);
// This app's own search box finds things in the graph through window.omSelect.
// Dots are drawn after the link lines and over them. Otherwise every line that leaves a dot towards
// the viewer shows on its face, and on the dark centre dot that is a flicker of pale lines while turning.
const dot = "new THREE.MeshLambertMaterial({ color: new THREE.Color(n.color), transparent: true, opacity: 1 }),\n  );";
const source = readFileSync(join(from, "app.js"), "utf8");
if (!source.includes(dot)) throw new Error("sync-graph: the dot material in app.js has changed");
// The page around the graph is told what is open in it, so the browser's Back can close it.
const opened = "  selectedId = id;\n";
const closed = "  selectedId = null;\n  hoverId = null;\n";
if (!source.includes(opened) || !source.includes(closed)) throw new Error("sync-graph: select or closePanel in app.js has changed");
const known = "authEnabled = Boolean(me.auth_enabled);";
if (!source.includes(known)) throw new Error("sync-graph: the sign-in check in app.js has changed");
const script = source
  .replace(known, `${known}\n  window.omKnown = true;`)
  .replace(opened, `${opened}  window.parent.omSelected?.(id, all.get(id)?.label, all.get(id)?.kind);\n`)
  .replace(closed, `${closed}  window.parent.omSelected?.(null);\n`)
  .replaceAll('"/vendor/', '"/legacy/vendor/')
  // Signing in, or a session that ended, concerns the whole app, not only the graph inside it.
  .replaceAll("location.reload()", "(window.parent === window ? location : window.parent.location).reload()")
  .replace(dot, `${dot.replace("opacity: 1 }", "opacity: 1, depthTest: false }")}\n  sphere.renderOrder = 500;`);
// How the graph builds itself on open lives in graph-build.js, appended below. These edits hand the
// viewer's own build over to it: its timed batches, how a new dot grows, and how a new link shows.
const batches = ["  if (building) {\n    const total = Math.min(2500", "  const id = queue.shift();\n  const n = all.get(id);\n  if (n && !shown.has(id)) {"];
const wave = [
  [
    "      const p = reduceMotion ? 1 : Math.min(1, (t - n.__born) / 900);\n      fade = 1 - (1 - p) ** 3;\n      o.group.scale.setScalar(0.85 + 0.15 * fade);\n      if (p >= 1) {\n        o.group.scale.setScalar(1);\n        delete n.__born;",
    "      const p = reduceMotion ? 1 : Math.min(1, (t - n.__born) / (n.__ms || 900));\n      fade = n.__ms ? Math.min(1, (p * n.__ms) / 110) : 1 - (1 - p) ** 3;\n      o.group.scale.setScalar(!n.__ms ? 0.85 + 0.15 * fade : n.__ms > 200 ? 1 + 2 * (p - 1) ** 3 + 1.55 * (p - 1) ** 2 : 0.6 + 0.4 * (1 - (1 - p) ** 3));\n      if (p >= 1) {\n        o.group.scale.setScalar(1);\n        delete n.__born;\n        delete n.__ms;",
  ],
  [
    "  for (const l of linkObjs.values()) {\n    if (!l.__mat) continue;\n    const tg = l.__t || { color: LINK_BASE, op: 0.32 };",
    "  omPhotons(t);\n  omDots();\n  omLines();\n  for (const l of linkObjs.values()) {\n    if (!l.__mat) {\n      if (!big() || !l.__inScene) continue;\n      l.__mat = new THREE.LineBasicMaterial({ color: LINK_BASE.clone(), transparent: true, opacity: 0, depthWrite: false });\n    }\n    const tg = l.__t || { color: LINK_BASE, op: 0.32 };",
  ],
  [
    "    l.__mat.color.lerp(l.__override ?? tg.color, k);\n    l.__mat.opacity += ((lit ? tg.op : 0) - l.__mat.opacity) * (reduceMotion ? 1 : 1 - Math.exp(-dt / 420));",
    "    if (!lit) delete l.__wave;\n    else if (l.__wave === undefined) l.__wave = l.__hot || !building ? t : 0;\n    const wave = l.__wave && !reduceMotion ? Math.max(0, 1 - (t - l.__wave) / 450) : 0;\n    l.__mat.color.lerp(l.__override ?? tg.color, k);\n    if (wave) l.__mat.color.lerp(LINK_HI, wave);\n    l.__mat.opacity += ((lit ? Math.max(tg.op, 0.75 * wave) : 0) - l.__mat.opacity) * (reduceMotion ? 1 : 1 - Math.exp(-dt / (wave ? 60 : building ? 130 : 420)));",
  ],
  // Plain links are drawn together in one object (graph-build.js); the viewer draws only the special ones.
  ["  .linkWidth(0.35)\n", "  .linkVisibility(omDrawn)\n  .linkWidth(0.35)\n"],
  [
    "  Graph.linkDirectionalArrowLength(Graph.linkDirectionalArrowLength()).linkDirectionalParticles(\n    Graph.linkDirectionalParticles(),\n  );\n}",
    "  Graph.linkVisibility(Graph.linkVisibility()).linkDirectionalArrowLength(Graph.linkDirectionalArrowLength()).linkDirectionalParticles(\n    Graph.linkDirectionalParticles(),\n  );\n}",
  ],
  ['  setStatus("Memory ready");\n  setTimeout(startDrift, 1500);', '  setStatus("Memory ready");\n  setTimeout(omKeepPlaces, 2500);\n  setTimeout(startDrift, 150);'],
  // Working out where every dot goes freezes the page for a couple of seconds. Where the dots were
  // last time is kept, so a rebuild or a reload starts from there at once and only new dots are placed.
  [
    '  for (const n of all.values()) {\n    for (const k of ["x", "y", "z", "vx", "vy", "vz", "fx", "fy", "fz", "__held", "__born", "__dying"]) delete n[k];\n  }',
    '  const places = omPlaces();\n  let placed = 0;\n  for (const n of all.values()) {\n    const at = n.x !== undefined ? [n.x, n.y, n.z] : places[n.id];\n    for (const k of ["x", "y", "z", "vx", "vy", "vz", "fx", "fy", "fz", "__held", "__born", "__dying"]) delete n[k];\n    if (at) {\n      [n.x, n.y, n.z] = at;\n      placed++;\n    }\n  }',
  ],
  [
    "  Graph.warmupTicks(all.size < 300 ? 300 : all.size < 1500 ? 160 : 90).cooldownTicks(0);",
    "  Graph.warmupTicks(placed === all.size ? 0 : placed > all.size * 0.9 ? 6 : all.size < 300 ? 300 : all.size < 1500 ? 160 : 90).cooldownTicks(0);",
  ],
];
const [open, close] = batches.map((mark) => script.indexOf(mark));
if (open < 0 || close < open) throw new Error("sync-graph: the build batches in app.js have changed");
let alive = `${script.slice(0, open)}  if (building) return omStep();\n${script.slice(close)}`;
for (const [from, to] of wave) {
  if (!alive.includes(from)) throw new Error(`sync-graph: app.js no longer has: ${from.slice(0, 60)}`);
  alive = alive.replace(from, to);
}
const hooks = `
window.omSelect = (id) => select(id, true);
window.omClose = () => closePanel();
window.omWhere = (id) => { const n = all.get(id); return n && Graph.graph2ScreenCoords(n.x, n.y, n.z); };
window.omStats = () => {
  const r = Graph.renderer();
  let extras = 0;
  for (const n of all.values()) if (n.__o?.label) extras++;
  return { ...r.info.render, ...r.info.memory, programs: r.info.programs?.length, dpr: r.getPixelRatio(), nodes: all.size, links: linkObjs.size, labelled: extras, canvas: [r.domElement.width, r.domElement.height], heapMB: Math.round((performance.memory?.usedJSHeapSize || 0) / 1048576) };
};
window.omFly = (id) => { const n = all.get(id); if (n) { stopDrift(); flyTo(n); } };
window.omHover = (id) => { hoverId = id && all.has(id) ? id : null; retarget(); };
// Light a set of dots and dim the rest, for as long as the pointer is on what they belong to.
window.omLit = (ids) => {
  if (!ids?.length && omSeek.lit?.size) return omSeek.show();
  filterIds = ids && ids.length ? new Set(ids) : null;
  if (filterIds) for (const id of ids) if (all.get(id)?.kind === "memory") for (const near of adjacency.get(id) || []) if (all.get(near)?.kind !== "memory") filterIds.add(near);
  retarget();
};
`;
// Opened on its own, this copy of the viewer is only the screen for connecting an AI app; anything
// else belongs to the app around it.
const alone = 'if (window.parent === window && location.pathname !== "/connect") location.replace("/");';
writeFileSync(join(to, "app.js"), `${alone}\n${alive}\n${hooks}\n${readFileSync(join(here, "graph-build.js"), "utf8")}`);
