// Appended to the graph viewer's script by sync-graph.mjs: how the graph builds itself on open.
//
// The person at the centre sends signals out, and each signal wakes a neighbourhood. Every birth
// time is worked out once, up front: the centre appears alone, six signals leave it for six
// well-separated named dots, each of those wakes the named dots near it, and each named dot wakes
// its own memories, nearest first. A point of light always arrives before the thing it wakes.

const OM_LAUNCH = [160, 700, 1040, 1320, 1660, 2200]; // when each signal leaves: a rush in the middle, room at both ends
const OM_FLIGHT = 260;
const OM_PULLBACK = 3400;
const omDist = (a, b) => Math.hypot(a.x - b.x, a.y - b.y, a.z - b.z);
// The same small offset for the same dot every time, so waves don't land on a hard beat.
const omSway = (id) => {
  let h = 0;
  for (const ch of id) h = (h * 31 + ch.charCodeAt(0)) | 0;
  return ((h >>> 0) % 51) - 25;
};

function omPlan() {
  const core = all.get("me") || all.get("root");
  const nodes = queue.map((id) => all.get(id)).filter((n) => n && n.x !== undefined);
  const isCore = (n) => n.group === "core" || CORE_IDS.has(n.id);
  const named = (n) => n.group === "space" || n.group === "category" || n.group === "entity";
  const when = new Map();
  const shots = [];
  for (const n of nodes) if (isCore(n)) when.set(n.id, 0);
  const frame = nodes.filter(named);
  const leaves = nodes.filter((n) => !named(n) && !isCore(n));

  // Six named dots to aim at: well connected, and far from each other.
  const degree = (n) => adjacency.get(n.id)?.size ?? 0;
  const most = Math.max(1, ...frame.map(degree));
  const seeds = [];
  while (seeds.length < Math.min(OM_LAUNCH.length, frame.length)) {
    let best = null;
    let top = -1;
    for (const n of frame) {
      if (seeds.includes(n)) continue;
      const apart = seeds.length ? Math.min(...seeds.map((s) => omDist(s, n))) : 1;
      const score = apart * (0.35 + (0.65 * degree(n)) / most);
      if (score > top) [top, best] = [score, n];
    }
    seeds.push(best);
  }
  seeds.forEach((s, i) => {
    when.set(s.id, OM_LAUNCH[i] + OM_FLIGHT);
    if (core) shots.push({ a: core, b: s, at: OM_LAUNCH[i], ms: OM_FLIGHT, r: Math.max(2.2, radiusOf(s) * 0.7) });
  });

  // Every other named dot belongs to the nearest of the six and wakes as its wave reaches it.
  const hoods = seeds.map(() => []);
  for (const n of frame) {
    if (when.has(n.id)) continue;
    let k = 0;
    for (let i = 1; i < seeds.length; i++) if (omDist(seeds[i], n) < omDist(seeds[k], n)) k = i;
    hoods[k].push(n);
  }
  hoods.forEach((members, k) => {
    const seed = seeds[k];
    const far = Math.max(1, ...members.map((n) => omDist(seed, n)));
    for (const n of members) {
      const at = when.get(seed.id) + 60 + 380 * (omDist(seed, n) / far) + omSway(n.id);
      when.set(n.id, at);
      if (n.__landmark) shots.push({ a: seed, b: n, at: at - 200, ms: 200, r: Math.max(1.6, radiusOf(n) * 0.5) });
    }
  });

  // A memory wakes after the earliest named dot it is about, nearest to that dot first.
  const families = new Map();
  const loose = [];
  for (const n of leaves) {
    let base = null;
    for (const id of adjacency.get(n.id) || []) {
      const m = all.get(id);
      if (m && named(m) && when.has(id) && (!base || when.get(id) < when.get(base.id))) base = m;
    }
    if (!base) loose.push(n);
    else if (families.has(base)) families.get(base).push(n);
    else families.set(base, [n]);
  }
  for (const [base, kids] of families) {
    kids.sort((a, b) => omDist(base, a) - omDist(base, b));
    kids.forEach((n, i) => when.set(n.id, when.get(base.id) + 60 + 380 * (i / Math.max(1, kids.length - 1)) + omSway(n.id)));
    if (seeds.includes(base))
      for (const i of new Set([Math.floor(kids.length / 3), Math.floor((2 * kids.length) / 3)])) {
        const n = kids[i];
        if (n) shots.push({ a: base, b: n, at: when.get(n.id) - 200, ms: 200, r: 1.4 });
      }
  }
  // Memories about the person alone gather round the centre, nearest first, for the whole build.
  const ring = core ? loose.filter((n) => adjacency.get(n.id)?.has(core.id)) : [];
  const reach = Math.max(1, ...ring.map((n) => omDist(core, n)));
  for (const n of ring) when.set(n.id, 320 + 2700 * (omDist(core, n) / reach) + omSway(n.id));
  // Anything else follows whatever it is joined to; what is joined to nothing drifts in.
  let rest = loose.filter((n) => !when.has(n.id));
  for (let pass = 0; pass < 4 && rest.length; pass++) {
    const found = [];
    for (const n of rest) {
      let first = Infinity;
      for (const id of adjacency.get(n.id) || []) if (when.has(id)) first = Math.min(first, when.get(id));
      if (first < Infinity) found.push([n, first + 140 + omSway(n.id)]);
    }
    for (const [n, at] of found) when.set(n.id, at);
    rest = rest.filter((n) => !when.has(n.id));
  }
  for (const n of rest) when.set(n.id, 600 + 2400 * Math.random());

  const links = new Map();
  for (const l of linkObjs.values()) {
    delete l.__hot;
    for (const id of [endId(l.source), endId(l.target)]) {
      if (links.has(id)) links.get(id).push(l);
      else links.set(id, [l]);
    }
  }
  const list = [...when].map(([id, at]) => ({ id, at: Math.max(0, at) })).sort((a, b) => a.at - b.at);
  shots.sort((a, b) => a.at - b.at);
  const frameIds = new Set([...frame, ...nodes.filter(isCore)].map((n) => n.id));

  // The view starts a little closer and eases back while the graph grows; it does not turn yet.
  controls.autoRotate = false;
  const cam = Graph.camera();
  const away = cam.position.clone().sub(controls.target);
  omPhotons.cam = { t0: now(), dist: away.length() };
  cam.position.copy(controls.target).add(away.setLength(omPhotons.cam.dist * 0.92));
  if (!omPlan.listening) {
    omPlan.listening = true;
    // Touching the graph hands the view straight back and finishes the build at once.
    const take = () => {
      omPhotons.cam = null;
      if (omStep.plan) omStep.plan.rush = true;
    };
    for (const kind of ["pointerdown", "wheel"]) Graph.renderer().domElement.addEventListener(kind, take, { passive: true });
  }
  return { t0: now(), list, shots, links, frameIds, i: 0, j: 0, rush: false };
}

function omBirth(id, plan) {
  arrivals.delete(id);
  const n = all.get(id);
  if (!n || revealed.has(id)) return false;
  const framed = plan?.frameIds.has(id);
  n.__born = now();
  if (plan && !plan.rush) n.__ms = framed ? 280 : 190;
  if (n.__landmark && !CORE_IDS.has(id) && plan && !plan.rush)
    Object.assign(n, { __pulse: n.__born, __beats: 1, __pulseColor: LINK_HI.clone() });
  revealed.add(id);
  // The lines between named dots are the paths the signal took: those flash; the rest just fade in.
  if (framed) for (const l of plan.links.get(id) || []) {
    const other = endId(l.source) === id ? endId(l.target) : endId(l.source);
    if (plan.frameIds.has(other) && revealed.has(other)) l.__hot = true;
  }
  return true;
}

/** One beat of the build, standing in for the viewer's own batches. */
function omStep() {
  if (reduceMotion) {
    for (const id of queue) omBirth(id, null);
    queue.length = 0;
    retarget();
    pumpTimer = setTimeout(pump, 0);
    return;
  }
  const plan = (omStep.plan ??= omPlan());
  const elapsed = plan.rush ? Infinity : now() - plan.t0;
  let any = false;
  while (plan.i < plan.list.length && plan.list[plan.i].at <= elapsed) any = omBirth(plan.list[plan.i++].id, plan) || any;
  while (plan.j < plan.shots.length && plan.shots[plan.j].at <= elapsed) {
    const shot = plan.shots[plan.j++];
    if (!plan.rush) (omPhotons.live ??= []).push({ ...shot, t0: now() });
  }
  if (plan.i >= plan.list.length) {
    for (const id of queue) any = omBirth(id, plan) || any; // whatever arrived while it was building
    queue.length = 0;
    omStep.plan = null;
  }
  if (any) retarget();
  pumpTimer = setTimeout(pump, omStep.plan ? 30 : 0);
}

/** Every frame: move the points of light along, and ease the view back. */
function omPhotons(t) {
  const view = omPhotons.cam;
  if (view) {
    const p = Math.min(1, (t - view.t0) / OM_PULLBACK);
    const eased = p * p * p * (p * (p * 6 - 15) + 10);
    const cam = Graph.camera();
    const away = cam.position.clone().sub(controls.target);
    cam.position.copy(controls.target).add(away.setLength(view.dist * (0.92 + 0.08 * eased)));
    if (p >= 1) omPhotons.cam = null;
  }
  const live = (omPhotons.live ??= []);
  let mesh = omPhotons.mesh;
  if (!live.length && !mesh?.count) return;
  if (!mesh) {
    mesh = omPhotons.mesh = new THREE.InstancedMesh(
      new THREE.SphereGeometry(1, 12, 10),
      new THREE.MeshBasicMaterial({ color: LINK_HI, depthTest: false, transparent: true }),
      256,
    );
    mesh.frustumCulled = false;
    mesh.renderOrder = 600;
    Graph.scene().add(mesh);
  }
  mesh.material.color.copy(LINK_HI);
  const m = (omPhotons.matrix ??= new THREE.Matrix4());
  let kept = 0;
  for (const shot of live) {
    const p = (t - shot.t0) / shot.ms;
    if (p >= 1 || kept >= 256 || shot.a.x === undefined || shot.b.x === undefined) continue;
    const e = p * p * (3 - 2 * p);
    const size = shot.r * (0.45 + 0.55 * Math.sin(Math.PI * Math.min(1, p * 1.2)));
    m.makeScale(size, size, size).setPosition(
      shot.a.x + (shot.b.x - shot.a.x) * e,
      shot.a.y + (shot.b.y - shot.a.y) * e,
      shot.a.z + (shot.b.z - shot.a.z) * e,
    );
    mesh.setMatrixAt(kept, m);
    live[kept++] = shot;
  }
  live.length = kept;
  mesh.count = kept;
  mesh.instanceMatrix.needsUpdate = true;
}

// A big graph has thousands of links, and the viewer draws each one as its own object: thousands
// of draw calls a frame, and as many small buffers. Here every plain link is drawn as part of one
// object instead. The viewer keeps drawing only the few that need more than a line: the links of
// whatever is selected or pointed at (arrows, moving dots, a name on hover) and brand-new ones.
function omDrawn(l) {
  return !big() || touches(l) || !!l.__fresh;
}

function omLines() {
  let mesh = omLines.mesh;
  if (!big()) {
    if (mesh) mesh.visible = false;
    return;
  }
  if (!mesh || omLines.room < linkObjs.size) {
    if (mesh) {
      Graph.scene().remove(mesh);
      mesh.geometry.dispose();
    }
    omLines.room = Math.ceil(linkObjs.size * 1.25) + 64;
    const geometry = new THREE.BufferGeometry();
    for (const [name, size] of [["position", 3], ["color", 4]]) {
      const attribute = new THREE.BufferAttribute(new Float32Array(omLines.room * 2 * size), size);
      attribute.setUsage(THREE.DynamicDrawUsage);
      geometry.setAttribute(name, attribute);
    }
    omLines.material ??= new THREE.LineBasicMaterial({ vertexColors: true, transparent: true, depthWrite: false });
    mesh = omLines.mesh = new THREE.LineSegments(geometry, omLines.material);
    mesh.frustumCulled = false;
    mesh.raycast = () => {};
    Graph.scene().add(mesh);
  }
  mesh.visible = true;
  const position = mesh.geometry.attributes.position;
  const color = mesh.geometry.attributes.color;
  const at = position.array;
  const ink = color.array;
  let k = 0;
  for (const l of linkObjs.values()) {
    const m = l.__mat;
    if (!m || !l.__inScene || m.opacity < 0.004 || omDrawn(l)) continue;
    const a = typeof l.source === "object" ? l.source : all.get(l.source);
    const b = typeof l.target === "object" ? l.target : all.get(l.target);
    if (!a || !b || a.x === undefined || b.x === undefined) continue;
    const p = k * 6;
    at[p] = a.x;
    at[p + 1] = a.y;
    at[p + 2] = a.z;
    at[p + 3] = b.x;
    at[p + 4] = b.y;
    at[p + 5] = b.z;
    const c = k * 8;
    ink[c] = ink[c + 4] = m.color.r;
    ink[c + 1] = ink[c + 5] = m.color.g;
    ink[c + 2] = ink[c + 6] = m.color.b;
    ink[c + 3] = ink[c + 7] = m.opacity;
    k++;
  }
  mesh.geometry.setDrawRange(0, k * 2);
  position.needsUpdate = true;
  color.needsUpdate = true;
}

// The dots get the same treatment as the links: in a big graph every dot is drawn as part of one
// object. Each dot's own sphere stays where it was, hidden, because pointing at and clicking a dot
// is worked out from it; only the drawing moves here. The dots are drawn after the link lines and
// hide each other by depth, so a line never shows across a dot's face.
function omDots() {
  let mesh = omDots.mesh;
  if (!big()) {
    if (mesh?.visible) {
      mesh.visible = false;
      for (const n of all.values()) if (n.__o) n.__o.sphere.visible = true;
    }
    return;
  }
  if (!mesh || omDots.room < shown.size) {
    if (mesh) {
      Graph.scene().remove(mesh);
      mesh.dispose();
    }
    omDots.room = Math.ceil(shown.size * 1.25) + 64;
    omDots.geometry ??= new THREE.SphereGeometry(1, 10, 8);
    omDots.material ??= new THREE.MeshLambertMaterial({ color: 0xffffff, transparent: true });
    mesh = omDots.mesh = new THREE.InstancedMesh(omDots.geometry, omDots.material, omDots.room);
    mesh.instanceMatrix.setUsage(THREE.DynamicDrawUsage);
    mesh.frustumCulled = false;
    mesh.renderOrder = 500;
    mesh.raycast = () => {};
    Graph.scene().add(mesh);
  }
  mesh.visible = true;
  const m = (omDots.matrix ??= new THREE.Matrix4());
  let k = 0;
  for (const id of shown) {
    const o = all.get(id)?.__o;
    if (!o) continue;
    if (o.sphere.visible) o.sphere.visible = false;
    if (!o.group.visible) continue;
    const n = all.get(id);
    // A dot that is leaving shrinks away; one arriving already grows in through its own scale.
    const size = n.__r0 * o.sphere.scale.x * o.group.scale.x * (n.__dying ? o.sphere.material.opacity : 1);
    const at = o.group.position;
    mesh.setMatrixAt(k, m.makeScale(size, size, size).setPosition(at.x, at.y, at.z));
    mesh.setColorAt(k, o.sphere.material.color);
    k++;
  }
  mesh.count = k;
  mesh.instanceMatrix.needsUpdate = true;
  if (mesh.instanceColor) mesh.instanceColor.needsUpdate = true;
}

// While the agent looks through memory the graph shows where it is looking. A point of light runs
// from the centre to the named thing a found memory belongs to, then on to the memory itself, which
// lights as the light lands. Everything it has not reached stays dim until the search is let go.
function omSeek(ids) {
  const state = omSeek;
  state.lit ??= new Set();
  state.timers ??= [];
  if (!ids) {
    omThink(false);
    for (const timer of state.timers) clearTimeout(timer);
    state.timers.length = 0;
    state.lit.clear();
    filterIds = null;
    return retarget();
  }
  const core = all.get("me");
  const land = (n, after) =>
    state.timers.push(
      setTimeout(() => {
        state.lit.add(n.id);
        Object.assign(n, { __pulse: now(), __beats: 1, __pulseColor: LINK_HI.clone() });
        state.show();
      }, after),
    );
  const fly = (a, b, after, ms, r) => {
    if (reduceMotion || a === b) return;
    state.timers.push(setTimeout(() => (omPhotons.live ??= []).push({ a, b, ms, r, t0: now() }), after));
  };
  if (core && !state.lit.size) {
    state.lit.add("me");
    state.show();
  }
  omThink(true);
  let turn = 0;
  for (const id of ids) {
    const n = all.get(id);
    if (!n || !shown.has(id) || state.lit.has(id)) continue;
    const start = reduceMotion ? 0 : turn++ * 55;
    // Through the named thing it is about, when there is one in view.
    let via = null;
    for (const near of adjacency.get(id) || []) {
      const m = all.get(near);
      if (m && m !== core && m.kind !== "memory" && shown.has(near)) {
        via = m;
        break;
      }
    }
    let at = start;
    if (via && core) {
      if (!state.lit.has(via.id)) {
        fly(core, via, at, 320, Math.max(1.8, radiusOf(via) * 0.6));
        at += reduceMotion ? 0 : 320;
        land(via, at);
      }
      fly(via, n, at, 260, 1.5);
      at += reduceMotion ? 0 : 260;
    } else if (core) {
      fly(core, n, at, 460, 1.5);
      at += reduceMotion ? 0 : 460;
    }
    land(n, at);
  }
}
omSeek.show = () => {
  filterIds = new Set(omSeek.lit);
  retarget();
};
// When the reply is written, only what it used stays lit.
// While the work goes on, the lit part of the graph stays alive: every moment a point of light runs
// from a named thing to one of its lit memories, or between two lit memories that touch, and the one
// it reaches beats once.
function omThink(on) {
  clearInterval(omThink.timer);
  omThink.timer = null;
  if (!on || reduceMotion) return;
  omThink.timer = setInterval(() => {
    if (document.hidden) return;
    const lit = [...omSeek.lit].map((id) => all.get(id)).filter((n) => n && n.kind === "memory" && shown.has(n.id));
    if (!lit.length) return;
    for (let k = 0; k < Math.min(3, Math.ceil(lit.length / 12)); k++) {
      const n = lit[Math.floor(Math.random() * lit.length)];
      const near = [...(adjacency.get(n.id) || [])].map((id) => all.get(id)).filter((m) => m && m.id !== "me" && omSeek.lit.has(m.id) && shown.has(m.id));
      if (!near.length) continue;
      const from = near[Math.floor(Math.random() * near.length)];
      const ms = 380 + Math.random() * 260;
      (omPhotons.live ??= []).push({ a: from, b: n, ms, r: 1.4, t0: now() });
      setTimeout(() => omThink.timer && Object.assign(n, { __pulse: now(), __beats: 1, __pulseColor: LINK_HI.clone() }), ms);
    }
  }, 420);
}
function omKeep(ids) {
  omThink(false);
  for (const timer of omSeek.timers || []) clearTimeout(timer);
  if (omSeek.timers) omSeek.timers.length = 0;
  omSeek.lit = new Set();
  for (const id of ids || []) {
    if (!shown.has(id)) continue;
    omSeek.lit.add(id);
    for (const near of adjacency.get(id) || []) if (all.get(near)?.kind !== "memory" && shown.has(near)) omSeek.lit.add(near);
  }
  if (!omSeek.lit.size) return omSeek(null);
  omSeek.show();
}
// Something was just changed: it lights and beats a few times, wherever the search is.
window.omBeat = (id) => {
  const n = all.get(id);
  if (!n || !shown.has(id)) return;
  Object.assign(n, { __pulse: now(), __beats: 3, __pulseColor: LINK_HI.clone() });
  if (omSeek.lit?.size) {
    omSeek.lit.add(id);
    omSeek.show();
  }
};
window.omSeek = omSeek;
window.omThinking = () => ({ on: Boolean(omThink.timer), photons: omPhotons.live?.length ?? 0 });
window.omKeep = omKeep;

// Where each dot sits, kept between visits so the graph does not have to be laid out from nothing again.
function omPlaces() {
  try {
    const kept = JSON.parse(localStorage.om_places || "{}");
    const out = {};
    for (const [id, at] of Object.entries(kept && typeof kept === "object" ? kept : {})) {
      if (Array.isArray(at) && at.length === 3 && at.every(Number.isFinite)) out[id] = at;
    }
    return out;
  } catch {
    return {};
  }
}
function omKeepPlaces() {
  try {
    const out = {};
    for (const n of all.values()) if (n.x !== undefined) out[n.id] = [Math.round(n.x), Math.round(n.y), Math.round(n.z)];
    // A page that never drew the graph (the consent screen) has nothing to keep, and must not wipe what is kept.
    if (Object.keys(out).length) localStorage.om_places = JSON.stringify(out);
  } catch {}
}
window.addEventListener("pagehide", omKeepPlaces);

// The page around the graph has the account menu; its "Connected apps" opens the window here, and
// is told while that window is up so it can step out of the way.
window.omConnect = async () => {
  window.parent.omModal?.(true);
  // The instructions differ with and without sign-in, so they wait until this page knows which it is.
  for (let i = 0; i < 40 && !window.omKnown; i++) await new Promise((r) => setTimeout(r, 100));
  openConnect();
};
$("connect-dialog").addEventListener("close", () => window.parent.omModal?.(false));
