// test_lattice_view.mjs: the lattice-view Herdr app mod's pure modules against the bundled fixture.
// Node only, no dependencies: node tests/herdr_app/test_lattice_view.mjs
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { dirname, join } from "node:path";
import { fileURLToPath } from "node:url";

const here = dirname(fileURLToPath(import.meta.url));
const MOD = join(here, "..", "..", "plugins", "shoal-herdr-app", "mods", "lattice-view");
const M = await import(join(MOD, "model.js"));
const L = await import(join(MOD, "layout.js"));
const G = await import(join(MOD, "geom.js"));
const R = await import(join(MOD, "replay.js"));
const D = await import(join(MOD, "depth.js"));
const S = await import(join(MOD, "scene.js"));
const SP = await import(join(MOD, "sphere.js"));
const doc = JSON.parse(readFileSync(join(MOD, "fixtures", "graph-v1.json"), "utf8"));

const A = "alpha-20261101-000000";
const B = "beta-20261101-000000";
let n = 0;
function test(name, fn) {
  try {
    fn();
    n++;
    console.log(`ok ${n} ${name}`);
  } catch (e) {
    console.error(`FAIL ${name}\n${e.stack}`);
    process.exit(1);
  }
}
const finiteDeep = (v) => {
  if (typeof v === "number") return Number.isFinite(v);
  if (Array.isArray(v)) return v.every(finiteDeep);
  if (v && typeof v === "object") return Object.values(v).every(finiteDeep);
  return true;
};

const global = M.buildModel(doc, "global");
const alpha = M.buildModel(doc, A);
const vis = (vm, id) => vm.byId.get(id).visual;

test("node visual classes per state", () => {
  const exp = {
    [`${A}:core`]: "working", [`${A}:dist-ci`]: "local-ci", [`${A}:bench`]: "remote-ci", [`${A}:tune`]: "prompt",
    [`${A}:integration`]: "auth", [`${A}:addressing`]: "queued", [`${A}:registry`]: "unknown", [`${A}:scribe`]: "handover",
    [`${B}:research`]: "peer", [`${B}:analysis`]: "upstream", [`${B}:archive`]: "excluded", [`${B}:pool`]: "lease", [`${B}:drift`]: "other",
  };
  for (const [id, key] of Object.entries(exp)) assert.equal(vis(global, id).key, key, id);
  const auth = vis(global, `${A}:integration`);
  assert.equal(auth.color, M.PALETTE.auth);
  assert.equal(auth.urgency, 0);
  assert.ok(auth.ring && auth.halo.period <= 700, "auth pulses fastest");
  for (const [id, v] of global.byId) if (v.visual.halo && v.kind === "role" && id !== `${A}:integration`) assert.ok(v.visual.halo.period > auth.halo.period, `${id} pulses slower than auth`);
  assert.equal(vis(global, `${B}:research`).border, "dashed");
  assert.equal(vis(global, `${A}:registry`).border, "dotted");
  assert.ok(vis(global, `${A}:dist-ci`).hatch > 0 && vis(global, `${B}:analysis`).hatch > 0);
  assert.equal(vis(global, `${B}:research`).shape, "circle", "the agent's type is in the hover card");
  assert.equal(vis(global, `${A}:core`).shape, "circle");
});

test("every salient wait is distinguishable", () => {
  const keys = ["auth", "ask", "prompt", "design", "assign", "sources", "local-ci", "remote-ci", "research-proto", "lease", "upstream", "peer", "handover", "refill", "hold", "other"];
  const sig = (k) => { const s = M.STATE_STYLE[k]; return [s.color, s.badge ?? "", s.hatch ?? 0, s.border ?? "", s.fill].join("|"); };
  assert.equal(new Set(keys.map(sig)).size, keys.length, "each wait has its own encoding");
  const l = M.STATE_STYLE["local-ci"], r = M.STATE_STYLE["remote-ci"];
  assert.notEqual(l.badge, r.badge);
  assert.notEqual(l.hatch, r.hatch);
  // a research or prototyping run reads apart from both CI waits: its own badge, hatch and a dashed outline
  const rp = M.STATE_STYLE["research-proto"];
  for (const ci of [l, r]) {
    assert.notEqual(rp.badge, ci.badge);
    assert.notEqual(rp.hatch, ci.hatch);
    assert.notEqual(rp.border, ci.border);
  }
  assert.equal(rp.spinner, true, "a run, so it spins like CI");
  assert.equal(M.stateKey({ state: { class: "wait", event: "research-proto", group: "research" } }), "research-proto");
  assert.equal(M.stateKey({ state: { class: "wait", event: "", group: "research" } }), "research-proto");
  assert.ok(M.LEGEND_GROUPS.find((g) => g.id === "waiting").keys.includes("research-proto"));
  assert.ok(M.STATE_RANK.includes("research-proto"));
});

test("unknown event and class are tolerated", () => {
  const drift = global.byId.get(`${B}:drift`);
  assert.equal(drift.visual.key, "other");
  assert.match(drift.visual.label, /warmup-v6/, "raw event name shown");
  assert.ok(M.cardLines(global, drift.id).rows.some(([, v]) => v.includes("warmup-v6")));
  assert.equal(M.stateKey({ state: { class: "brand-new-class" } }), "unknown");
  assert.equal(M.stateKey({ state: { class: "wait", event: "", group: "system" } }), "system");
  assert.equal(M.stateKey(null), "unknown");
  assert.doesNotThrow(() => M.nodeVisual({}));
  assert.doesNotThrow(() => M.nodeVisual({ kind: 7, state: { class: 3, event: {} } }));
  for (const bad of [null, {}, { nodes: "x", edges: 5 }, { nodes: [{ id: "a", state: null }], edges: [{ src: "a", dst: "b" }] }]) {
    const vm = M.buildModel(bad, "global");
    assert.ok(Array.isArray(vm.nodes));
    assert.doesNotThrow(() => L.layoutGraph(vm));
  }
  assert.ok(M.legendEntries(global).states.some((s) => s.key === "other"));
});

test("needs-you ordering: auth > ask/prompt > design > assign > stalls", () => {
  assert.deepEqual(global.needsYou.map((r) => r.id), [`${A}:integration`, `${A}:tune`, `${A}:registry`]);
  const mk = (id, cls, event, since) => ({ id, kind: "role", state: { class: cls, event, since_s: since } });
  const rows = M.needsYouList([
    mk("stall", "unknown", "", 9999), mk("design", "wait", "user-design", 10), { ...mk("assign", "wait", "assignment", 50), state: { class: "wait", event: "assignment", since_s: 50, needs_you: true } },
    mk("quiet", "wait", "assignment", 60),
    mk("ask", "wait", "user-ask", 5), mk("prompt", "wait", "user-prompt", 500), mk("auth", "wait", "user-auth", 1), mk("busy", "work", "turn", 1),
  ]);
  assert.deepEqual(rows.map((r) => r.id), ["auth", "prompt", "ask", "design", "assign", "stall"],
    "an empty queue needs you only when its status row says so (one rule with the agents list)");
});

test("edge bucketing by color x tier (and cross-host dash)", () => {
  const buckets = M.edgeBuckets(global.edges);
  const seen = new Map();
  for (const b of buckets) for (const e of b.edges) { assert.ok(!seen.has(e.id), "one bucket per edge"); seen.set(e.id, b); }
  assert.equal(seen.size, global.edges.length);
  assert.equal(new Set(buckets.map((b) => b.key)).size, buckets.length);
  for (const b of buckets) for (const e of b.edges) { assert.equal(e.cls, b.cls); assert.equal(e.color, b.color); }
  const cross = alpha.edges.find((e) => e.id === `${A}:core|${A}:scribe|msg`);
  assert.ok(cross.cross, "host-a -> host-b edge is cross-host");
  assert.deepEqual(seen.get(cross.id).dash, M.CROSS_HOST_DASH);
  // a single shoal keeps its own edges; the multi-shoal view merges each pair (its own test below)
  assert.equal(M.edgeBuckets(alpha.edges).find((b) => b.edges.some((e) => e.id === `${A}:core|${A}:dist-ci|msg`)).dash, null);
  const keep = M.incidentEdges(global, `${A}:tune`);
  const faded = M.edgeBuckets(global.edges, keep);
  assert.ok(faded.some((b) => b.tier === "fade"));
  assert.ok(faded.filter((b) => b.tier !== "fade").every((b) => b.edges.every((e) => keep.has(e.id))));
  assert.ok(global.edges.some((e) => e.flow) && global.edges.filter((e) => e.flow).every((e) => e.tier === "hot" || e.tier === "warm"));
  assert.ok(global.broadcasts.some((b) => b.src === `${A}:core`), "broadcast is a ripple, not an edge");
  assert.ok(!global.edges.some((e) => e.cls === "broadcast"));
});

test("the multi-shoal view merges each pair into one edge with both directions in its card", () => {
  const ids = global.edges.map((e) => [e.src, e.dst].sort().join("|"));
  assert.equal(new Set(ids).size, ids.length, "one edge per pair of nodes");
  const mk = (src, dst, cls, n1, n24, tier = "warm") => ({ id: `${src}|${dst}|${cls}`, src, dst, cls, tier, color: "#fff", bend: 0.14,
    rate: n1, n_rate: 0, n_1h: n1, n_24h: n24, last_age_s: 60, shoal: "s", flow: false, flowMs: 0, cross: false, stale: false,
    open: null, recent: [{ summary: `${src}->${dst}`, age_s: 60 }] });
  const [m] = M.mergePairs([mk("s:a", "s:b", "msg", 2, 5), mk("s:b", "s:a", "ask", 1, 1, "hot"), mk("s:a", "s:b", "offer", 0, 1, "cold")]);
  assert.equal(m.id, "s:a|s:b|pair");
  assert.equal(m.cls, "ask", "drawn as its most important class");
  assert.equal(m.tier, "hot", "its hottest tier");
  assert.equal(m.heads, "both", "traffic both ways: arrowheads at both ends");
  assert.deepEqual([m.n_1h, m.n_24h], [3, 7]);
  assert.deepEqual([m.dirs.fwd.n_24h, m.dirs.back.n_24h], [6, 1]);
  assert.deepEqual(m.dirs.fwd.classes.sort(), ["msg", "offer"]);
  const one = M.mergePairs([mk("s:b", "s:a", "msg", 1, 2)])[0];
  assert.equal(one.heads, "src", "a reverse-only pair points back at its source end");
  // the card shows each direction on its own row
  const vm = { edges: [m], byId: new Map([["s:a", { label: "a", host: "h1" }], ["s:b", { label: "b", host: "h1" }]]) };
  const card = M.edgeCardLines(vm, m.id);
  assert.equal(card.title, "a ↔ b");
  assert.ok(card.rows.some(([k, v]) => k === "a → b" && v.startsWith("2 / 6")), JSON.stringify(card.rows));
  assert.ok(card.rows.some(([k, v]) => k === "b → a" && v.startsWith("1 / 1") && v.includes("ask")), JSON.stringify(card.rows));
  // a single shoal keeps its per-class edges
  assert.ok(alpha.edges.some((e) => e.id.endsWith("|msg")) && !alpha.edges.some((e) => e.id.endsWith("|pair")));
});

test("an open ask reads as an ask over a CI wait, and a seat's card names its host", () => {
  const role = (event, asks) => ({ id: "s:r", kind: "role", state: { class: "wait", event, needs_you: asks.length > 0 }, work: { asks } });
  assert.equal(M.stateKey(role("local-ci", ["merge it?"])), "ask");
  assert.equal(M.stateKey(role("local-ci", [])), "local-ci");
  assert.equal(M.stateKey(role("user-prompt", ["x?"])), "prompt", "a wait that already needs you keeps its look");
  const d = structuredClone(doc);
  d.nodes.push({ id: "ext:seat", kind: "external", label: "seat", host: "host-z", saved: true,
    standalone: { harness: "claude", id: "abcd1234", state: "alive", dismissed: false }, state: { class: "unknown" }, metrics: {} });
  const vm = M.buildModel(d, "global");
  assert.ok(M.cardLines(vm, "ext:seat").rows.some(([k, v]) => k === "host" && v === "host-z"));
});

test("writers that are no roles and wrote to each other lay out, and a moved one is its role in the global view", () => {
  // 2026-12-07: three roles moved to a new shoal; their old shoal's messages between them broke the global view
  const d = structuredClone(doc);
  const gone = [`${A}:gone-a`, `${A}:gone-b`];
  for (const id of gone) d.nodes.push({ id, kind: "writer", shoal: A, label: id.split(":")[1], alias_of: null, state: { class: "unknown" }, metrics: {} });
  const home = d.nodes.find((n) => n.kind === "role" && n.shoal === B).id;
  d.nodes.push({ id: `${A}:moved`, kind: "writer", shoal: A, label: "moved", alias_of: home, state: { class: "unknown" }, metrics: {} });
  const msg = (src, dst) => d.edges.push({ id: `${src}|${dst}|msg`, src, dst, class: "msg", n_rate: 1, n_1h: 1, n_24h: 1, rate_per_h: 1, last_ts: null, last_age_s: 30, shoal: A });
  msg(gone[0], gone[1]); msg(gone[1], gone[0]); msg(`${A}:moved`, gone[0]);
  for (const view of ["global", A, B]) {
    const vm = M.buildModel(d, view), lay = L.layoutGraph(vm);
    assert.ok(finiteDeep([...lay.pos.values()]), view);
    assert.ok(finiteDeep(S.buildScene(vm, lay, { width: 1000, height: 700, tf: G.identity() }).items), view);
  }
  const vm = M.buildModel(d, "global");
  assert.ok(!vm.byId.has(`${A}:moved`) && vm.foldOf.get(`${A}:moved`) === home, "the moved role's old name has no node of its own");
  assert.ok(vm.edges.some((e) => [e.src, e.dst].sort().join() === [home, gone[0]].sort().join()), "its traffic is the role's");
  assert.ok(M.buildModel(d, A).byId.has(`${A}:moved`), "its old shoal's own view still shows the name it wrote under");
});

test("2026-12-07: a role's other names fold into it in the global view: its traffic merged, nothing counted twice", () => {
  const d = structuredClone(doc), [r1, r2] = d.nodes.filter((n) => n.kind === "role" && n.shoal === B), core = `${A}:core`;
  const old1 = `${A}:old-1`, old2 = `${A}:old-2`, ext = "ext:old-1";
  for (const [id, kind, of] of [[old1, "writer", r1.id], [old2, "writer", r2.id], [ext, "external", r1.id]]) d.nodes.push({ id, kind, shoal: kind === "writer" ? A : null, label: id.split(":")[1], alias_of: of, saved: false, state: { class: "unknown" }, metrics: {} });
  d.edges = []; // only these
  const edge = (src, dst, cls, n, age, extra = {}) => d.edges.push({ id: `${src}|${dst}|${cls}`, src, dst, class: cls, n_rate: 0, n_1h: n, n_24h: 2 * n, rate_per_h: n, last_ts: null, last_age_s: age, shoal: A, cross_host: false, recent: [{ ts: "", age_s: age, kind: "info", summary: `${src} ${age}` }], ...extra });
  edge(r1.id, core, "msg", 1, 900);
  edge(old1, core, "msg", 2, 300);
  edge(ext, core, "msg", 4, 600);
  edge(core, old1, "msg", 8, 1200);
  edge(old1, old2, "msg", 16, 60);
  edge(r1.id, r2.id, "msg", 32, 30);
  edge(old1, r1.id, "msg", 64, 10); // to its own new name (a move's hand-over): no line
  edge(ext, r1.id, "alias", 0, null, { structural: true });
  edge(old1, `${A}:*`, "broadcast", 1, 4000);
  edge(r1.id, `${B}:*`, "broadcast", 2, 100);
  const vm = M.buildModel(d, "global"), pair = (a, b) => vm.edges.filter((e) => [e.src, e.dst].sort().join() === [a, b].sort().join());
  for (const id of [old1, old2, ext]) assert.ok(!vm.byId.has(id) && !vm.edges.some((e) => e.src === id || e.dst === id), `${id} is not drawn`);
  const [e] = pair(r1.id, core), dir = (x, src) => (x.src === src ? x.dirs.fwd : x.dirs.back);
  assert.equal(pair(r1.id, core).length, 1, "one line to a role, whichever names the traffic went by");
  assert.deepEqual([e.n_1h, e.n_24h, dir(e, r1.id).n_1h, dir(e, core).n_1h], [15, 30, 7, 8], "each message once, in its direction");
  assert.deepEqual([e.last_age_s, e.recent.map((x) => x.age_s)], [300, [300, 600, 900]], "its newest events, of all three names");
  assert.equal(pair(r1.id, r2.id)[0].n_1h, 48, "two moved roles' old traffic is theirs");
  assert.equal(vm.edges.length, 2, "nothing to itself, no tether to itself");
  assert.equal(e.cross, Boolean(r1.host && vm.byId.get(core).host && r1.host !== vm.byId.get(core).host), "the hosts are the role's");
  assert.deepEqual(vm.broadcasts.map((b) => [b.src, b.rate]), [[r1.id, 3]], "one ripple");
  assert.deepEqual([...vm.neighbors.get(r1.id)].sort(), [core, r2.id].sort());
  // a saved standalone session of a role's name keeps its node (its own card and actions) and its tether
  d.nodes.find((n) => n.id === ext).saved = true;
  const kept = M.buildModel(d, "global");
  assert.ok(kept.byId.has(ext) && kept.edges.some((x) => [x.src, x.dst].includes(ext) && x.dirs));
  // a role not in view (hidden) folds nothing away: its other name is all there is of it
  assert.ok(M.buildModel(d, "global", { hidden: [r2.id] }).byId.has(old2));
  // a packet to or from an old name flies from the role
  const src = readFileSync(join(MOD, "main.js"), "utf8");
  assert.match(src, /const src = this\.vm\.foldOf\.get\(e\.src\) \?\? e\.src/);
  for (const view of ["global", A]) { const v = M.buildModel(d, view), lay = L.layoutGraph(v); assert.ok(finiteDeep(S.buildScene(v, lay, { width: 1000, height: 700, tf: G.identity() }).items), view); }
});

test("blocked-on edges present; alias edge in global view only", () => {
  const bo = (vm) => vm.edges.filter((e) => e.cls === "blocked-on").map((e) => e.id).sort();
  // the multi-shoal view merges each pair into one edge, drawn as its most important class (a blocker)
  assert.deepEqual(bo(global), [`${A}:core|${A}:dist-ci|pair`, `${B}:analysis|${B}:research|pair`]);
  assert.deepEqual(bo(alpha), [`${A}:core|${A}:dist-ci|blocked-on`]);
  const saved = structuredClone(doc);
  saved.nodes.find((n) => n.id === "ext:research").saved = true;
  assert.ok(M.buildModel(saved, "global").edges.some((e) => e.cls === "alias"), "a saved seat of a role's name is tethered to it");
  assert.ok(!global.edges.some((e) => e.cls === "alias") && global.foldOf.has("ext:research"), "any other is the role itself");
  assert.ok(!alpha.edges.some((e) => e.cls === "alias"));
  assert.ok(!M.buildModel(doc, B).edges.some((e) => e.cls === "alias"));
  assert.ok(alpha.byId.has("ext:research") && alpha.byId.has("user"), "per-shoal keeps its externals and the hub");
  assert.ok(!alpha.byId.has(`${B}:analysis`));
});

test("layout determinism (same input, same positions)", () => {
  for (const vm of [global, alpha]) {
    const a = L.layoutGraph(vm), b = L.layoutGraph(M.buildModel(doc, vm.view));
    for (const [id, p] of a.pos) assert.deepEqual(p, b.pos.get(id), id);
    assert.deepEqual(a.sats, b.sats);
  }
});

test("warm start is stable and nothing is NaN", () => {
  for (const vm of [global, alpha]) {
    const a = L.layoutGraph(vm);
    const b = L.layoutGraph(vm, a.pos);
    let max = 0;
    for (const [id, p] of a.pos) max = Math.max(max, G.dist(p, b.pos.get(id)));
    assert.ok(max < 1, `warm start moved ${max}`);
    assert.ok(finiteDeep([...a.pos.values()]) && finiteDeep(a.sats) && finiteDeep(a.tethers.map((t) => [t.from, t.to])));
    const ids = [...a.pos.keys()];
    for (let i = 0; i < ids.length; i++) for (let j = i + 1; j < ids.length; j++) assert.ok(G.dist(a.pos.get(ids[i]), a.pos.get(ids[j])) > 10, `${ids[i]} overlaps ${ids[j]}`);
    // a new node warm-starts the rest: the old ones stay near
    const l = new L.Layout();
    l.update(vm).run();
    const before = new Map([...l.pos].map(([k, p]) => [k, { ...p }]));
    const doc2 = structuredClone(doc);
    doc2.nodes.push({ id: `${A}:extra`, kind: "role", shoal: A, slug: "extra", label: "extra", host: "host-a", state: { class: "idle" } });
    l.update(M.buildModel(doc2, vm.view)).run();
    assert.ok(finiteDeep([...l.pos.values()]));
    assert.ok(l.pos.has(`${A}:extra`));
    for (const [k, p] of before) assert.ok(G.dist(p, l.pos.get(k)) < 220, `${k} jumped`);
  }
});

test("hosts: tags, bands, job-host tethers, summaries", () => {
  for (const n of global.nodes.filter((x) => x.kind === "role")) assert.ok(n.hostColor, `${n.id} has a host tag`);
  assert.equal(global.hostColor.get("host-a"), M.HOST_COLORS[0]);
  const bench = global.byId.get(`${A}:bench`);
  assert.equal(bench.jobHost, "host-b");
  assert.equal(global.byId.get(`${A}:core`).jobHost, null);
  const g = L.layoutGraph(global), a = L.layoutGraph(alpha);
  assert.deepEqual(g.tethers.map((t) => [t.id, t.host]), [[bench.id, "host-b"]]);
  assert.equal(g.tethers[0].to, null, "global view: no host region, a chip at the node instead");
  assert.equal(g.anchors.size, 0, "no host pills in the global view");
  assert.ok(a.tethers[0].to, "per shoal: the tether ends at the host band");
  assert.deepEqual(a.bands.map((b) => b.host).sort(), ["host-a", "host-b"]);
  assert.ok(a.anchors.get("host-b").band);
  const hs = new Map(M.hostSummaries(global).map((h) => [h.name, h]));
  assert.equal(hs.get("host-a").home, true);
  assert.equal(hs.get("host-b").jobsIn, 1);
  assert.equal(hs.get("host-a").roles + hs.get("host-b").roles, global.nodes.filter((x) => x.kind === "role").length);
  assert.ok(M.legendEntries(global).hosts.length === 2);
});

test("grants: role badge and operator count", () => {
  assert.equal(vis(global, `${A}:integration`).grants, 1);
  assert.equal(vis(global, "user").grants, 1);
  assert.equal(vis(global, "user").badge, "4", "3 asks + 1 grant");
  assert.equal(global.shoals.find((s) => s.id === A).grants, 1);
  const sc = S.buildScene(global, L.layoutGraph(global), { width: 1000, height: 700, tf: G.identity() });
  assert.ok(sc.items.some((i) => i.id === `grant-bg-${A}:integration`));
});

test("scene: layers, encodings, hit testing, no NaN", () => {
  for (const vm of [global, alpha]) {
    const lay = L.layoutGraph(vm);
    const tf = G.fitTransform(G.boundsOf([...lay.pos.values()], 40), { width: 1000, height: 700 });
    const packets = [{ seq: 1, kind: "packet", src: `${A}:core`, dst: `${A}:dist-ci`, color: "#ffffff", phase: "go", ms: 900 }];
    const sc = S.buildScene(vm, lay, { width: 1000, height: 700, tf, hover: `${A}:tune`, packets });
    assert.ok(finiteDeep(sc.items), "no NaN in the display list");
    assert.equal(sc.items[0].id, "bg");
    const ids = sc.items.map((i) => i.id);
    assert.equal(new Set(ids).size, ids.length, "unique element ids");
    assert.ok(sc.items.some((i) => i.t === "box" && i.loops?.some((l) => l.prop === "opacity")), "native halo loops");
    assert.ok(sc.items.some((i) => i.frames), "marching dots use frames");
    assert.ok(sc.items.some((i) => i.id === "pk-1" && i.transitions.some((t) => t.prop === "left")));
    const hatches = sc.items.filter((i) => i.bg?.kind === "slash").map((i) => i.bg.interval);
    assert.ok(new Set(hatches).size >= 2, "hatch steps differ");
    for (const h of sc.hits) assert.equal(G.hitNode(sc.hits, { x: h.x + 1, y: h.y - 1 }), h.id);
    assert.equal(G.hitNode(sc.hits, { x: -500, y: -500 }), null);
    assert.ok(sc.items.some((i) => i.id === `tether-${A}:bench`));
  }
  const sc = S.buildScene(global, L.layoutGraph(global), { width: 1000, height: 700, tf: G.identity() });
  assert.ok(sc.discs.length === 2 && G.hitDisc(sc.discs, sc.discs[1]) === sc.discs[1].id);
  assert.ok(S.buildScene(global, L.layoutGraph(global), { width: 800, height: 600, tf: G.identity(), motion: "off" }).items.every((i) => !i.frames && !i.loops?.length));
});

test("geometry: pan/zoom round trip, fit, curves", () => {
  const tf = { k: 1.7, tx: 33, ty: -12 };
  const p = { x: 123.4, y: -56.7 };
  const back = G.toWorld(tf, G.toScreen(tf, p));
  assert.ok(Math.abs(back.x - p.x) < 1e-9 && Math.abs(back.y - p.y) < 1e-9);
  const anchor = { x: 400, y: 300 };
  const w0 = G.toWorld(tf, anchor);
  // GPUI: wheel up (X button 4) and a trackpad swipe the same way arrive as a positive delta.y
  const z = G.zoomAt(tf, anchor, G.wheelFactor(120));
  const w1 = G.toWorld(z, anchor);
  assert.ok(z.k > tf.k && Math.abs(w0.x - w1.x) < 1e-9 && Math.abs(w0.y - w1.y) < 1e-9, "wheel up zooms in, keeping the anchor");
  assert.ok(G.zoomAt(tf, anchor, G.wheelFactor(-120)).k < tf.k, "wheel down zooms out");
  assert.ok(G.wheelFactor(4) > 1 && G.wheelFactor(4) < 1.05 && G.wheelFactor(-4) < 1, "small trackpad pixel deltas: same sign, small steps");
  assert.ok(Math.abs(G.wheelFactor(40) * G.wheelFactor(-40) - 1) < 1e-12, "up then down returns");
  assert.equal(G.wheelFactor(1e6), 2, "one event zooms at most 2x");
  assert.equal(G.wheelFactor(NaN), 1);
  assert.equal(G.zoomAt(tf, anchor, 1e9).k, 4);
  const panned = G.panBy(tf, 10, -5);
  assert.deepEqual(G.toScreen(panned, p), { x: G.toScreen(tf, p).x + 10, y: G.toScreen(tf, p).y - 5 });
  const b = { x: -300, y: -200, w: 600, h: 400 };
  const f = G.fitTransform(b, { width: 800, height: 500 }, 20);
  const tl = G.toScreen(f, { x: b.x, y: b.y }), br = G.toScreen(f, { x: b.x + b.w, y: b.y + b.h });
  assert.ok(tl.x >= 19.9 && tl.y >= 19.9 && br.x <= 780.1 && br.y <= 480.1);
  const c = G.edgeCurve({ x: 0, y: 0 }, { x: 100, y: 0 }, { bend: 0.2, trimA: 10, trimB: 10 });
  assert.ok(Math.abs(G.dist(c.p0, { x: 0, y: 0 }) - 10) < 1e-6);
  const rev = G.edgeCurve({ x: 100, y: 0 }, { x: 0, y: 0 }, { bend: 0.2 });
  assert.ok(Math.sign(c.c1.y) !== Math.sign(rev.c1.y), "a->b and b->a bow apart");
  const pts = G.samplesBySpacing(c, 12);
  assert.ok(pts.length >= 5 && finiteDeep(pts));
  assert.equal(G.arrowHead(c).length, 3);
  // dot 0 at frames 0..3: head, then the tail as the head moves on to dots 1, 2, 3
  assert.deepEqual(S.dotFrames(0, 4), ["●", "•", "·", " "]);
  assert.equal(S.dotFrames(1, 4)[1], "●");
  assert.equal(S.dotFrames(2, 4)[2], S.DOT_GLYPHS[0], "dot i is bright at frame i: motion runs src -> dst");
  assert.equal(G.withAlpha("#abc", 1), "#aabbccff");
});

test("event diff by seq", () => {
  const ev = doc.events;
  const first = M.diffEvents(null, ev);
  assert.deepEqual(first.fresh, [], "first read is the baseline");
  assert.equal(first.lastSeq, 103);
  assert.deepEqual(M.diffEvents(103, ev).fresh, []);
  const more = [...ev, { seq: 105, src: "a" }, { seq: 104, src: "b" }, { seq: "x" }];
  const d = M.diffEvents(103, more);
  assert.deepEqual(d.fresh.map((e) => e.seq), [104, 105]);
  assert.equal(d.lastSeq, 105);
  assert.equal(M.diffEvents(101, ev).fresh.length, 2);
  let last = first.lastSeq;
  for (let t = 1; t < 6; t++) {
    const r = M.diffEvents(last, [...ev, ...M.demoEvents(doc, t)]);
    assert.ok(r.fresh.length >= 1, `demo tick ${t} produces an event`);
    last = r.lastSeq;
  }
});

test("feed contract deltas: writer nodes, structural/stale/cross_host edges, status, job, host counts, cursor reset", () => {
  const d = structuredClone(doc);
  d.nodes.push({ id: `${A}:writer:ghost`, kind: "writer", shoal: A, label: "ghost", host: "host-a", state: { class: "unknown" } });
  d.edges.push({ id: `${A}:writer:ghost|${A}:core|msg`, src: `${A}:writer:ghost`, dst: `${A}:core`, class: "msg", n_rate: 0, n_1h: 1, n_24h: 1, rate_per_h: 0.2, last_ts: null, last_age_s: null, shoal: A });
  const bo = d.edges.find((e) => e.id === `${B}:research|${B}:analysis|blocked-on`);
  Object.assign(bo, { last_ts: null, last_age_s: null, structural: true, stale: true, cross_host: false });
  d.edges.find((e) => e.id === `${A}:core|${A}:scribe|msg`).cross_host = false;
  const tune = d.nodes.find((x) => x.id === `${A}:tune`);
  Object.assign(tune.state, { source: "status", quality: ["no-native-probe"] });
  const dist = d.nodes.find((x) => x.id === `${A}:dist-ci`);
  dist.state.job = { unit: "ci-gpu-1", host: "host-b", placed: true, granted: true, started_age_s: 120 };
  d.hosts = [{ id: "host:host-a", name: "host-a", home: true, roles: 11, working: 3, waiting: 6, needs_you: 2, msgs_1h: 40 }, { id: "host:host-b", name: "host-b", home: false, roles: 4 }];
  for (const view of ["global", A]) {
    const vm = M.buildModel(d, view);
    const w = vm.byId.get(`${A}:writer:ghost`);
    assert.ok(w, `writer node in ${view}`);
    assert.equal(w.visual.key, "writer-unknown");
    assert.equal(w.visual.border, "dashed");
    const lay = L.layoutGraph(vm);
    assert.ok(finiteDeep([...lay.pos.values()]));
    const sc = S.buildScene(vm, lay, { width: 900, height: 600, tf: G.identity() });
    assert.ok(finiteDeep(sc.items));
  }
  const vm = M.buildModel(d, "global");
  // per-class edges are a single shoal's (the multi-shoal view merges each pair)
  const e = M.buildModel(d, B).edges.find((x) => x.id === bo.id);
  assert.equal(e.tier, "stale");
  assert.equal(e.last_age_s, null);
  assert.equal(M.edgeBuckets([e])[0].coreAlpha, M.TIER_STYLE.stale.coreAlpha);
  assert.ok(M.TIER_STYLE.stale.coreAlpha < M.TIER_STYLE.struct.coreAlpha, "stale blockers draw fainter");
  assert.equal(M.buildModel(d, A).edges.find((x) => x.id === `${A}:core|${A}:scribe|msg`).cross, false, "the feed's cross_host wins");
  const card = M.cardLines(vm, `${A}:tune`);
  assert.ok(card.rows.find(([k]) => k === "state")[1].startsWith("~ "), "status readings are marked");
  assert.ok(card.rows.some(([k, v]) => k === "quality" && v.includes("no-native-probe")));
  assert.equal(vm.byId.get(`${A}:dist-ci`).jobHost, "host-b", "state.job.host counts as a job host");
  assert.ok(M.cardLines(vm, `${A}:dist-ci`).rows.some(([k, v]) => k === "job" && v.includes("ci-gpu-1")));
  const hs = new Map(M.hostSummaries(vm).map((h) => [h.name, h]));
  assert.equal(hs.get("host-a").roles, 11);
  assert.equal(hs.get("host-a").msgsPerH, 40);
  assert.equal(hs.get("host-b").roles, 4);
  // the shoal's writer has no node of its own: its status is on the middle of the circle
  for (const view of ["global", A]) {
    const nvm = M.buildModel(d, view);
    assert.ok(!nvm.nodes.some((x) => x.kind === "system"));
    assert.ok(finiteDeep(S.buildScene(nvm, L.layoutGraph(nvm), { width: 900, height: 600, tf: G.identity() }).items));
  }
  // a bad cursor comes back with cursor_reset and a full tail: a new baseline, nothing replayed
  assert.equal(M.eventsSince(103, { events: [...doc.events, { seq: 200 }] }).fresh.length, 1);
  const reset = M.eventsSince(500, { cursor_reset: true, events: doc.events });
  assert.deepEqual(reset.fresh, []);
  assert.equal(reset.lastSeq, 103);
});

const MO = await import(join(MOD, "motion.js"));

test("motion tiers: wake sources per tier, budgets, auto resolution", () => {
  const lay = L.layoutGraph(global);
  const tf = G.fitTransform(G.boundsOf([...lay.pos.values()], 40), { width: 1000, height: 700 });
  const packets = [{ seq: 1, kind: "packet", src: `${A}:core`, dst: `${A}:dist-ci`, color: "#ffffff", phase: "go", ms: 900 }];
  const scene = (tier, budget, vm = global, l = lay) => S.buildScene(vm, l, { width: 1000, height: 700, tf, packets, policy: MO.motionPolicy(tier, budget) });
  const loops = (sc) => sc.items.filter((i) => i.loops?.length).length;
  const frames = (sc) => sc.items.filter((i) => i.frames);
  const full = scene("full"), bal = scene("balanced"), low = scene("low"), off = scene("off");
  assert.ok(loops(full) > 0 && full.items.some((i) => i.t === "spin"));
  for (const sc of [bal, low, off]) assert.equal(loops(sc), 0, "only full uses loops (30 fps wakes)");
  for (const sc of [bal, low, off]) assert.ok(!sc.items.some((i) => i.t === "spin"));
  assert.ok(new Set(frames(bal).map((i) => i.frames.ms)).size === 1, "balanced: one shared frame interval");
  assert.ok(frames(bal).every((i) => i.frames.ms >= 180));
  const balDotEdges = new Set(frames(bal).filter((i) => i.id.startsWith("dot-")).map((i) => i.id.replace(/-\d+$/, "")));
  assert.ok(balDotEdges.size > 0 && balDotEdges.size <= 6, "balanced: dots on the top edges only");
  assert.ok(bal.items.some((i) => i.id.startsWith("pk-")), "balanced keeps packets");
  assert.ok(!frames(low).some((i) => i.id.startsWith("dot-")), "low: no marching dots");
  assert.ok(!low.items.some((i) => i.id.startsWith("pk-")), "low: no packets");
  assert.equal(low.animated, 0, "low: zero animated elements by default (a window frame is the cost on CPU)");
  const blink = scene("low", { frame_ms: 900 });
  const lowPulses = frames(blink).map((i) => i.id.slice("pulse-".length));
  assert.ok(lowPulses.length > 0 && lowPulses.every((id) => global.byId.get(id).visual.needsYou), "low + frame_ms: only needs-you blink");
  assert.ok(frames(blink).every((i) => i.frames.ms === 900));
  assert.equal(MO.motionPolicy("low", { frame_ms: 100 }).frameMs, 500, "low blinks no faster than 500 ms");
  assert.equal(off.animated, 0);
  assert.equal(frames(off).length + off.items.filter((i) => i.transitions?.length).length, 0, "off: nothing animates");
  // low with nothing needing attention: zero animated elements
  const calm = structuredClone(doc);
  for (const x of calm.nodes) if (x.kind === "role" && x.state?.class !== "work") x.state = { class: "idle" };
  const cvm = M.buildModel(calm, "global");
  assert.equal(scene("low", null, cvm, L.layoutGraph(cvm)).animated, 0);
  // budget overrides
  assert.equal(frames(scene("balanced", { max_dots: 0 })).filter((i) => i.id.startsWith("dot-")).length, 0);
  assert.ok(frames(scene("balanced", { frame_ms: 400 })).every((i) => i.frames.ms === 400));
  assert.equal(frames(scene("low", { frame_ms: 800, max_pulses: 1 })).length, 1);
  assert.ok(!scene("balanced", { packets: false }).items.some((i) => i.id.startsWith("pk-")));
  assert.equal(MO.motionPolicy("off", { max_dots: 50, packets: true }).maxDots, 0);
  // auto
  assert.equal(MO.resolveTier("auto", {}).tier, "balanced");
  assert.equal(MO.resolveTier("auto", { renderer: "cpu" }).tier, "low");
  assert.equal(MO.resolveTier("auto", { renderer: "gpu" }).tier, "full");
  assert.equal(MO.resolveTier("auto", { renderer: "gpu", pulse: true }).tier, "balanced");
  assert.equal(MO.resolveTier("auto", { renderer: "cpu", focused: false }).tier, "off");
  assert.equal(MO.resolveTier("low", { renderer: "gpu", focused: false }).tier, "low", "an explicit tier is kept");
  assert.equal(MO.rendererFromProcess("A=1\0VK_ICD_FILENAMES=/usr/share/vulkan/icd.d/lvp_icd.x86_64.json\0"), "cpu");
  assert.equal(MO.rendererFromProcess("VK_ICD_FILENAMES=/usr/share/vulkan/icd.d/nvidia_icd.json"), "gpu");
  assert.equal(MO.rendererFromProcess("LIBGL_ALWAYS_SOFTWARE=1"), "cpu");
  assert.equal(MO.rendererFromProcess("", "7f00 r-xp /usr/lib/libvulkan_lvp.so"), "cpu");
  assert.equal(MO.rendererFromProcess("HOME=/x", ""), null);
  assert.deepEqual(MO.MOTION_CYCLE, ["auto", "full", "balanced", "low", "off"]);
  // static rate encoding: busier edges draw wider without any motion
  const b = M.edgeBuckets([{ id: "a", cls: "msg", tier: "warm", rate: 0.2, color: "#fff" }, { id: "b", cls: "msg", tier: "warm", rate: 5, color: "#fff" }]);
  assert.equal(b.length, 2);
  assert.ok(b.find((x) => x.band === 2).core > b.find((x) => x.band === 0).core);
});

test("render gating: unchanged polls skip the redraw; low and off space data redraws out", () => {
  const vm1 = M.buildModel(doc, "global");
  const same = M.buildModel(structuredClone(doc), "global");
  assert.equal(M.visualSignature(vm1), M.visualSignature(same));
  const demo = { ...doc, events: [...doc.events, ...M.demoEvents(doc, 3)], ts: "2026-11-02T20:00:04Z", cursor: "next" };
  assert.equal(M.visualSignature(M.buildModel(demo, "global")), M.visualSignature(vm1), "new events and a new ts alone change nothing drawn");
  const d2 = structuredClone(doc);
  d2.shoals[0].metrics.msgs_1h = 99;
  assert.notEqual(M.visualSignature(M.buildModel(d2, "global")), M.visualSignature(vm1));
  assert.equal(M.urgentSignature(M.buildModel(d2, "global")), M.urgentSignature(vm1));
  const d3 = structuredClone(doc);
  d3.nodes.find((x) => x.id === `${A}:core`).state = { class: "wait", event: "user-ask", group: "human" };
  assert.notEqual(M.urgentSignature(M.buildModel(d3, "global")), M.urgentSignature(vm1));
  const base = { sig: 2, urgentSig: 1, lastSig: 1, lastUrgentSig: 1, sinceMs: 4000 };
  assert.equal(MO.shouldRender({ ...base, sig: 1 }), false, "nothing changed");
  assert.equal(MO.shouldRender({ ...base, renderMs: 0 }), true);
  assert.equal(MO.shouldRender({ ...base, renderMs: 15000 }), false, "low: not yet");
  assert.equal(MO.shouldRender({ ...base, renderMs: 15000, sinceMs: 16000 }), true);
  assert.equal(MO.shouldRender({ ...base, renderMs: 30000, urgentSig: 9 }), true, "what needs you changed: at once");
  assert.ok(MO.motionPolicy("low").renderMs > 0 && MO.motionPolicy("off").renderMs >= MO.motionPolicy("low").renderMs && MO.motionPolicy("full").renderMs === 0);
});

test("labels: no overlaps, right ellipsis, alias labels hidden beside their role", () => {
  assert.equal(S.fitText("short", 100, 10), "short");
  const long = S.fitText("a-very-long-role-name-indeed", 90, 10);
  assert.ok(long.endsWith("…") && "a-very-long-role-name-indeed".startsWith(long.slice(0, -1)), "ellipsis from the right");
  const d = structuredClone(doc);
  d.nodes.find((x) => x.id === `${A}:addressing`).label = "addressing-with-a-much-longer-name";
  d.nodes.find((x) => x.id === "ext:research").saved = true; // not folded: drawn beside its role
  for (const view of ["global", A]) {
    const vm = M.buildModel(d, view);
    const lay = L.layoutGraph(vm);
    const sc = S.buildScene(vm, lay, { width: 1100, height: 720, tf: G.fitTransform(G.boundsOf([...lay.pos.values()], 60), { width: 1100, height: 720 }), policy: MO.motionPolicy("off") });
    const labels = sc.items.filter((i) => i.id.startsWith("label-"));
    for (let i = 0; i < labels.length; i++) for (let j = i + 1; j < labels.length; j++) {
      const a = labels[i], b = labels[j];
      const est = (x) => ({ x: x.x, y: x.y, w: x.text.length * x.size * 0.6, h: x.h });
      const ea = est(a), eb = est(b);
      const hit = ea.x < eb.x + eb.w && eb.x < ea.x + ea.w && ea.y < eb.y + eb.h && eb.y < ea.y + ea.h;
      assert.ok(!hit, `${view}: ${a.id} overlaps ${b.id}`);
    }
    // cluster titles ("ALPHA r12", "2 need you") are obstacles too
    const titles = sc.items.filter((i) => i.id.startsWith("disc-label-") || i.id.startsWith("disc-needs-")).map((t) => { const w = t.text.length * t.size * 0.6; return { x: t.x + t.w / 2 - w / 2, y: t.y, w, h: t.h }; });
    for (const l of labels.filter((x) => !vm.byId.get(x.id.slice("label-".length))?.kind?.startsWith("role"))) {
      const el = { x: l.x, y: l.y, w: l.text.length * l.size * 0.6, h: l.h };
      for (const t of titles) assert.ok(!(el.x < t.x + t.w && t.x < el.x + el.w && el.y < t.y + t.h && t.y < el.y + el.h), `${view}: ${l.id} overlaps a cluster title`);
    }
    for (const n of vm.nodes.filter((x) => x.kind === "role")) assert.ok(labels.some((l) => l.id === `label-${n.id}`), `${n.id} keeps its label`);
    const lab = labels.find((l) => l.id === `label-${A}:addressing`);
    if (lab) assert.ok(lab.text.endsWith("…"));
    if (view === "global") assert.ok(!labels.some((l) => l.id === "label-ext:research"), "aliased external label hidden beside its role");
  }
});


test("hover card: inside the canvas, flipped near edges, capped when tall", () => {
  const size = { width: 720, height: 740 };
  const inside = (b) => b.x >= 8 - 1e-9 && b.y >= 8 - 1e-9 && b.x + b.w <= size.width - 8 + 1e-9 && b.y + b.h <= size.height - 8 + 1e-9;
  const mid = G.placeCard({ x: 200, y: 200, r: 10 }, size, 300, 200);
  assert.ok(inside(mid) && mid.x > 200, "room on the right: beside the node, right");
  const right = G.placeCard({ x: 600, y: 200, r: 10 }, size, 300, 200);
  assert.ok(inside(right) && right.x + right.w < 600, "near the right edge: flipped left of the node");
  const low = G.placeCard({ x: 200, y: 700, r: 10 }, size, 300, 260);
  assert.ok(inside(low) && low.y + low.h <= 720 + 1e-9 && low.y < 700, "near the bottom: flipped above, ending near the node");
  const tall = G.placeCard({ x: 650, y: 690, r: 10 }, size, 300, 2000);
  assert.ok(inside(tall) && tall.h === size.height - 16 && tall.maxH === size.height - 16, "taller than the canvas: capped");
  for (let x = 0; x <= size.width; x += 60) for (let y = 0; y <= size.height; y += 60) assert.ok(inside(G.placeCard({ x, y, r: 12 }, size, 300, 420)), `card at ${x},${y}`);
  // every card line is one line: long items and blockers are cut, the full text kept for a tooltip
  const d = structuredClone(doc);
  const core = d.nodes.find((x) => x.id === `${A}:core`);
  core.work.next[0].blocker = "upstream: a release that carries the fix, then a long explanation ".repeat(4);
  const card = M.cardLines(M.buildModel(d, "global"), `${A}:core`);
  const long = card.links.find((l) => l.text.length > 100);
  assert.ok(long);
  const cut = S.fitText(long.text, 276, 10.5);
  assert.ok(cut.length < long.text.length && cut.endsWith("…") && long.text.startsWith(cut.slice(0, -1)));
});

test("renderer probe: environment forcing wins, then hardware drivers outrank the lavapipe ICD", () => {
  const line = (path, i) => `7f${(0x1000 + i).toString(16)}000-7f${(0x1001 + i).toString(16)}000 r-xp 00000000 103:02 ${1000 + i} ${path}`;
  const maps = (paths) => paths.map(line).join("\n");
  const lib = "/usr/lib/x86_64-linux-gnu/";
  const mesaIcds = ["libvulkan_lvp.so", "libvulkan_intel.so", "libvulkan_intel_hasvk.so", "libvulkan_radeon.so", "libvulkan_nouveau.so", "libvulkan_asahi.so", "libvulkan_gfxstream.so", "libvulkan_virtio.so"].map((f) => lib + f);
  // the laptop: the Vulkan loader maps every installed ICD, lavapipe included, plus the NVIDIA driver
  const laptop = maps([lib + "libvulkan.so.1.3.275", ...mesaIcds, lib + "libGLX_nvidia.so.590.48.01", lib + "libnvidia-glvkspirv.so.590.48.01", lib + "libnvidia-glcore.so.590.48.01", lib + "libEGL_mesa.so.0.0.0", "/dev/nvidia0", "/dev/nvidiactl", "/dev/dri/renderD129"]);
  const laptopEnv = "HOME=/home/<user>\0DISPLAY=:0\0XDG_SESSION_TYPE=wayland\0";
  assert.equal(MO.rendererFromProcess(laptopEnv, laptop), "gpu", "laptop: all ICDs plus nvidia, no forcing env");
  assert.equal(MO.rendererFromProcess(laptopEnv), null, "the environment alone says nothing there");
  // the dev server: a virtual display, lavapipe selected by the environment
  const devEnv = "DISPLAY=:17\0VK_ICD_FILENAMES=/usr/share/vulkan/icd.d/lvp_icd.x86_64.json\0VK_DRIVER_FILES=/usr/share/vulkan/icd.d/lvp_icd.x86_64.json\0";
  const devMaps = maps([lib + "libvulkan.so.1.3.204", lib + "libvulkan_lvp.so"]);
  assert.equal(MO.rendererFromProcess(devEnv), "cpu", "dev server: VK_ICD_FILENAMES names lavapipe");
  assert.equal(MO.rendererFromProcess(devEnv, laptop), "cpu", "a forcing environment wins over any maps");
  assert.equal(MO.rendererFromProcess("", devMaps), "cpu", "software only: just libvulkan_lvp");
  assert.equal(MO.rendererFromProcess("GALLIUM_DRIVER=llvmpipe", laptop), "cpu");
  assert.equal(MO.rendererFromProcess("LIBGL_ALWAYS_SOFTWARE=1", laptop), "cpu");
  assert.equal(MO.rendererFromProcess("LIBGL_ALWAYS_SOFTWARE=true"), "cpu");
  assert.equal(MO.rendererFromProcess("SHOAL_LATTICE_RENDERER=cpu", laptop), "cpu");
  assert.equal(MO.rendererFromProcess("SHOAL_LATTICE_RENDERER=gpu", devMaps), "gpu");
  assert.equal(MO.rendererFromProcess("VK_DRIVER_FILES=/usr/share/vulkan/icd.d/radeon_icd.x86_64.json", devMaps), "gpu");
  // an AMD or Intel desktop: every Mesa ICD mapped, and the render node the driver draws through
  assert.equal(MO.rendererFromProcess("", maps([...mesaIcds, "/dev/dri/renderD128"])), "gpu");
  assert.equal(MO.rendererFromProcess("", maps([lib + "libvulkan_radeon.so"])), "gpu", "a hardware ICD and no software one");
  // every Mesa ICD and no device node (a GPU-less box with Mesa installed): unknown, auto stays balanced
  assert.equal(MO.rendererFromProcess("", maps(mesaIcds)), null);
  assert.equal(MO.resolveTier("auto", { renderer: MO.rendererFromProcess(laptopEnv, laptop) }).tier, "full");
  assert.equal(MO.resolveTier("auto", { renderer: MO.rendererFromProcess(devEnv, devMaps) }).tier, "low");
});

test("layout stability: same nodes never move; an added node leaves the rest in place", () => {
  for (const view of ["global", A]) {
    const l = new L.Layout();
    l.update(M.buildModel(doc, view)).run();
    const before = new Map([...l.pos].map(([k, p]) => [k, { ...p }]));
    // the same graph with every metric, state age, rate and item changed: identical positions
    const d = structuredClone(doc);
    for (const x of d.nodes) {
      x.metrics = { ...(x.metrics ?? {}), done_24h: 40, msgs_out_1h: 30, msgs_in_1h: 12, context_k: 180 };
      if (x.state) x.state.since_s = (x.state.since_s ?? 0) + 3600;
      if (Array.isArray(x.work?.done_recent)) x.work.done_recent = x.work.done_recent.slice(0, 1);
    }
    for (const e of d.edges) Object.assign(e, { n_1h: 50, rate_per_h: 50, n_rate: 9, last_age_s: 2 });
    // global: some edges go quiet too (per shoal, an external with no traffic leaves the view)
    if (view === "global") d.edges = d.edges.filter((e, i) => i % 3 !== 0 || e.class === "blocked-on" || e.class === "alias");
    assert.equal(L.layoutKey(M.buildModel(d, view)), L.layoutKey(M.buildModel(doc, view)), `${view}: same node set`);
    d.nodes.reverse();
    l.update(M.buildModel(d, view));
    assert.equal(l.moved, false, `${view}: same node set, nothing to move`);
    l.run();
    for (const [k, p] of before) assert.deepEqual(l.pos.get(k), p, `${view}: ${k} moved on a metrics-only poll`);
    // one external writer appears, talking to a role: everything else stays within epsilon
    const d2 = structuredClone(doc);
    d2.nodes.push({ id: "ext:newcomer", kind: "external", label: "newcomer", state: { class: "unknown" } });
    d2.edges.push({ id: `ext:newcomer|${A}:core|msg`, src: "ext:newcomer", dst: `${A}:core`, class: "msg", n_rate: 1, n_1h: 1, n_24h: 1, rate_per_h: 1, last_ts: null, last_age_s: 30, shoal: A });
    l.update(M.buildModel(d2, view)).run();
    assert.ok(l.pos.has("ext:newcomer") && finiteDeep([...l.pos.values()]));
    let max = 0;
    for (const [k, p] of before) max = Math.max(max, G.dist(p, l.pos.get(k)));
    if (view === "global") assert.ok(max < 0.5, `${view}: an added external moved the others by ${max}`);
    else assert.ok(max < 220, `${view}: ${max}`);
  }
  // a role added to one shoal: the other shoal does not move
  const l = new L.Layout();
  l.update(M.buildModel(doc, "global")).run();
  const before = new Map([...l.pos].map(([k, p]) => [k, { ...p }]));
  const d3 = structuredClone(doc);
  d3.nodes.push({ id: `${B}:extra`, kind: "role", shoal: B, slug: "extra", label: "extra", host: "host-a", state: { class: "idle" } });
  l.update(M.buildModel(d3, "global")).run();
  for (const [k, p] of before) if (k.startsWith(A)) assert.ok(G.dist(p, l.pos.get(k)) < 0.5, `${k} moved for a role added to the other shoal`);
  // f: a full layout from scratch is the deterministic cold layout
  l.update(M.buildModel(doc, "global"), { relayout: true }).run();
  const cold = L.layoutGraph(M.buildModel(doc, "global"));
  for (const [k, p] of cold.pos) assert.deepEqual(l.pos.get(k), p, `relayout ${k}`);
});

test("fit: every node, label, chip and cluster ring inside the canvas with a margin", () => {
  const d = structuredClone(doc);
  d.nodes.find((x) => x.id === `${A}:addressing`).label = "addressing-with-a-much-longer-name";
  for (const size of [{ width: 722, height: 740 }, { width: 1000, height: 560 }, { width: 520, height: 900 }]) {
    for (const view of ["global", A, B]) {
      const vm = M.buildModel(d, view);
      const lay = L.layoutGraph(vm);
      const tf = S.fitScene(vm, lay, size, { pad: 24, top: 48 });
      const sc = S.buildScene(vm, lay, { ...size, tf, policy: MO.motionPolicy("off") });
      const e = sc.extent;
      const where = `${view} at ${size.width}x${size.height}`;
      assert.ok(e.x0 >= 24 - 1 && e.x1 <= size.width - 24 + 1 && e.y0 >= 48 - 1 && e.y1 <= size.height - 24 + 1, `${where}: extent ${JSON.stringify(e)}`);
      for (const it of sc.items.filter((i) => i.id.startsWith("label-") || i.id.startsWith("tether-chip-"))) {
        const w = it.id.startsWith("label-") ? it.text.length * it.size * 0.6 : it.w;
        assert.ok(it.x >= 0 && it.x + w <= size.width && it.y >= 0 && it.y + it.h <= size.height, `${where}: ${it.id} clipped`);
      }
      for (const c of sc.discs) assert.ok(c.x - c.r >= 0 && c.x + c.r <= size.width && c.y - c.r >= 0 && c.y + c.r <= size.height, `${where}: ring ${c.id} clipped`);
      // a fit is centered, and the whole width or height is used
      const usedW = e.x1 - e.x0, usedH = e.y1 - e.y0;
      assert.ok(usedW >= size.width - 48 - 4 || usedH >= size.height - 72 - 4 || tf.k >= 1.6 - 1e-9, `${where}: fit uses the canvas`);
      assert.ok(Math.abs((e.x0 - 24) - (size.width - 24 - e.x1)) < 3, `${where}: centered`);
    }
  }
});

test("pulse model: a row per shoal, then up to five needs-you roles with event and host", () => {
  const pm = M.pulseModel(doc);
  assert.deepEqual(pm.shoals.map((s) => s.id), [A, B]);
  const a = pm.shoals[0];
  assert.equal(a.urgent, "auth");
  assert.equal(a.urgentColor, M.PALETTE.auth, "the dot takes the most urgent role state's color");
  assert.equal(a.needsYou, 2);
  assert.equal(pm.shoals[1].needsYou, 0);
  assert.deepEqual(pm.needs.map((r) => r.id), [`${A}:integration`, `${A}:tune`], "loudest first; stalls are not needs-you rows");
  assert.deepEqual([pm.needs[0].event, pm.needs[0].badge, pm.needs[0].host], ["user-auth", "⚷", "host-a"]);
  assert.equal(pm.more, 0);
  // capped at five, the rest counted
  const many = structuredClone(doc);
  for (let i = 0; i < 7; i++) many.nodes.push({ id: `${B}:ask${i}`, kind: "role", shoal: B, host: "host-b", state: { class: "wait", event: "user-ask", since_s: i } });
  const pm2 = M.pulseModel(many);
  assert.equal(pm2.needs.length, 5);
  assert.equal(pm2.more, 4);
  assert.equal(pm2.needs[0].id, `${A}:integration`, "auth still first");
  assert.equal(pm2.shoals[1].needsYou, 7);
  assert.equal(M.pulseModel(many, { maxNeeds: 2 }).needs.length, 2);
  // narrowed to one shoal by the `shoal` prop; an unknown shoal shows every shoal
  const only = M.pulseModel(many, { shoal: B });
  assert.deepEqual(only.shoals.map((s) => s.id), [B]);
  assert.ok(only.needs.every((r) => r.shoal === B));
  assert.equal(M.pulseModel(doc, { shoal: "gone-20261101-000000" }).shoals.length, 2);
  // render gating: the same doc hashes the same; a new needs-you role changes it
  assert.equal(M.pulseSignature(M.pulseModel(doc)), M.pulseSignature(M.pulseModel(structuredClone(doc))));
  assert.notEqual(M.pulseSignature(M.pulseModel(doc)), M.pulseSignature(pm2));
  assert.deepEqual(M.pulseModel({}).shoals, []);
  assert.ok(finiteDeep(pm2));
});

test("default view from the shoal prop: drilled in, Escape returns home, unknown shoal falls back", () => {
  assert.deepEqual(M.homeView(doc, A), { home: A, missing: false });
  assert.deepEqual(M.homeView(doc, null), { home: "global", missing: false });
  assert.deepEqual(M.homeView(doc, "global"), { home: "global", missing: false });
  assert.deepEqual(M.homeView(doc, "gone-20261101-000000"), { home: "global", missing: true });
  // the home shoal's view holds that constellation only (plus the hub and its externals)
  const home = M.buildModel(doc, M.homeView(doc, B).home);
  assert.equal(home.view, B);
  assert.equal(home.global, false);
  assert.ok(home.nodes.filter((nd) => nd.kind === "role").every((nd) => nd.shoal === B));
  assert.deepEqual(home.shoalsInView.map((s) => s.id), [B]);
  // Escape: unpin, then the legend, then back to the home view; nothing at home
  const H = A;
  assert.deepEqual(M.escapeStep({ pinned: "x", legend: true, view: B, home: H }), { pinned: null });
  assert.deepEqual(M.escapeStep({ legend: true, view: B, home: H }), { legend: false });
  assert.deepEqual(M.escapeStep({ view: B, home: H }), { view: H }, "another shoal goes back to the home shoal");
  assert.deepEqual(M.escapeStep({ view: "global", home: H }), { view: H }, "the global view goes back to the home shoal");
  assert.equal(M.escapeStep({ view: H, home: H }), null, "at home Escape does nothing");
  assert.deepEqual(M.escapeStep({ view: A, home: "global" }), { view: "global" }, "without a home shoal Escape goes global");
  assert.equal(M.escapeStep({ view: "global", home: "global" }), null);
});

test("shared focus: a node id or {node, shoal, t}; persisted and stale requests are not replayed", () => {
  const now = 1_000_000;
  const f = M.readFocus(`${A}:tune`, null, now);
  assert.equal(f.node, `${A}:tune`);
  assert.equal(f.shoal, A, "the shoal is read from the node id");
  assert.equal(M.readFocus(`${A}:tune`, f.key, now), null, "the same value twice is one request");
  const o = M.readFocus({ node: `${B}:pool`, shoal: B, t: now - 1000 }, f.key, now);
  assert.deepEqual([o.node, o.shoal, o.stale], [`${B}:pool`, B, undefined]);
  const again = M.readFocus({ node: `${B}:pool`, shoal: B, t: now }, o.key, now);
  assert.ok(again && again.node === `${B}:pool`, "a repeat click with a new t is a new request");
  const stale = M.readFocus({ node: `${B}:pool`, t: now - 200000 }, null, now);
  assert.equal(stale.stale, true);
  assert.equal(stale.node, null);
  const shoalOnly = M.readFocus({ shoal: B, node: null, t: now }, null, now);
  assert.deepEqual([shoalOnly.node, shoalOnly.shoal], [null, B]);
  for (const bad of [null, undefined, 3, "", {}, { t: now }, []]) assert.equal(M.readFocus(bad, null, now), null);
  // a copy starts with the persisted value as seen
  const persisted = { node: `${A}:core`, t: now - 5 };
  assert.equal(M.readFocus(persisted, M.focusKeyOf(persisted), now), null);
  assert.equal(M.focusKeyOf(null), null);
  assert.equal(M.FOCUS_KEY, "lattice.focus");
});

test("actions open on roles, shoals and saved standalone seats, on the feed's machine", () => {
  const exec = { kind: "exec", argv: ["shoal", "ui", "graph", "--json"], on: "lane-a" };
  const o = M.actionsOverlay(alpha, `${A}:core`, exec);
  assert.deepEqual(o, { mod: "shoal-actions", kind: "dialog", width: 640, height: 600, props: { shoal: A, role: "core", machine: "lane-a" } });
  assert.equal(M.actionsOverlay(alpha, `${A}:core`, { kind: "exec", on: null }).props.machine, null, "null is this computer");
  assert.equal(M.actionsOverlay(alpha, `${A}:core`, { kind: "file", path: "<feed>", on: "lane-b" }).props.machine, "lane-b");
  assert.equal(M.actionsOverlay(global, `${A}:core`, null).props.machine, null);
  const fx = M.actionsOverlay(alpha, `${A}:core`, { kind: "fixture" });
  assert.equal(fx.props.fixture, true, "a fixture copy opens the dialog on fixtures");
  assert.equal(fx.props.machine, null);
  assert.ok(!("fixture" in o.props), "a live copy does not");
  // a shoal's circle acts on that shoal, anywhere else on every shoal
  assert.deepEqual(M.scopeOverlay(alpha, A, exec).props, { shoal: A, role: null, machine: "lane-a" });
  assert.deepEqual(M.scopeOverlay(global, null, exec).props, { shoal: null, role: null, scope: "all", machine: "lane-a" });
  assert.equal(M.scopeOverlay(null, A, exec), null);
  // the hub, an external writer, a missing id or no model: no role to act on
  assert.equal(M.actionsOverlay(global, "user", exec), null);
  for (const nd of global.nodes.filter((x) => x.kind !== "role")) {
    const overlay = M.actionsOverlay(global, nd.id, exec);
    if (nd.kind === "external" && nd.saved && !nd.alias_of) {
      assert.equal(overlay.props.session, nd.seat ?? nd.label);
      assert.equal(overlay.props.machine, "lane-a");
    } else assert.equal(overlay, null, nd.id);
  }
  assert.equal(M.actionsOverlay(alpha, null, exec), null);
  assert.equal(M.actionsOverlay(alpha, "nope", exec), null);
  assert.equal(M.actionsOverlay(null, `${A}:core`, exec), null);
  // every role node in the fixture gets its own slug
  for (const nd of global.nodes.filter((x) => x.kind === "role")) {
    const p = M.actionsOverlay(global, nd.id, exec).props;
    assert.equal(p.shoal, nd.shoal);
    assert.equal(p.role, nd.slug ?? nd.label);
  }
});

test("edge cards: hit test, card lines, focus and signature", () => {
  const vm = M.buildModel(doc, A);
  const lay = L.layoutGraph(vm);
  const size = { width: 1280, height: 800 };
  const tf = S.fitScene(vm, lay, size);
  const id = `${A}:core|${A}:dist-ci|msg`;
  const sc = S.buildScene(vm, lay, { ...size, tf, motion: "off" });
  assert.equal(sc.edgeHits.length, vm.edges.filter((e) => lay.pos.get(e.src) && lay.pos.get(e.dst)).length);
  // the curve's middle hits this edge, or one running within the slop of it; far away hits nothing
  const at = sc.edgeScreen.get(id);
  assert.ok(at && Number.isFinite(at.x) && Number.isFinite(at.y));
  assert.equal(G.hitEdge(sc.edgeHits.filter((h) => h.id === id), at), id);
  assert.equal(G.hitEdge(sc.edgeHits, { x: -500, y: -500 }), null);
  assert.equal(G.hitEdge([], at), null);
  assert.equal(G.hitEdge(sc.edgeHits.filter((h) => h.id === id), { x: at.x + 40, y: at.y + 40 }, 5), null);

  const c = M.cardLines(vm, id);
  assert.equal(c.title, "core → dist-ci");
  assert.equal(c.subtitle, "msg");
  assert.deepEqual(c.rows[0], ["1h / 24h", "4 / 18"], "the rate window is no longer quoted: 1 h / 24 h");
  assert.deepEqual(c.links.map((l) => l.url), ["https://github.com/example-org/repo-one/pull/103", null], "newest first, a url only when the event has one");
  assert.ok(c.links[0].text.endsWith("PR 103 rebased; please rerun the GPU leg"), c.links[0].text);
  assert.equal(c.command, null);
  assert.equal(M.cardLines(vm, "nope|nope|msg"), null);
  // an edge from a feed without `recent` still has its card
  const bare = structuredClone(doc);
  for (const e of bare.edges) delete e.recent;
  assert.deepEqual(M.cardLines(M.buildModel(bare, A), id).links, []);

  // hovering an edge keeps it and its ends bright: a node hover's fade, on one edge
  const hov = S.buildScene(vm, lay, { ...size, tf, motion: "off", hover: id });
  assert.notDeepEqual(hov.items.filter((it) => it.t === "path" && it.id.startsWith("ec-")).map((it) => it.bg), sc.items.filter((it) => it.t === "path" && it.id.startsWith("ec-")).map((it) => it.bg));

  // a new event on the open edge redraws; on a closed one it does not
  const d2 = structuredClone(doc);
  const e2 = d2.edges.find((e) => e.id === id);
  e2.recent.unshift({ ts: "2026-11-02T20:00:30Z", age_s: 10, kind: "info", summary: "newer" });
  e2.n_24h += 1;
  assert.notEqual(M.visualSignature(M.buildModel(d2, A), id), M.visualSignature(vm, id));
  assert.equal(M.visualSignature(M.buildModel(d2, A)), M.visualSignature(vm));
});

test("the legend: five groups, what is on screen, the full key one click away", () => {
  assert.deepEqual(M.LEGEND_GROUPS.map((g) => g.id), ["you", "working", "waiting", "idle", "off"]);
  const grouped = M.LEGEND_GROUPS.flatMap((g) => g.keys);
  assert.equal(new Set(grouped).size, grouped.length, "a state is in one group");
  assert.deepEqual([...grouped].sort(), Object.keys(M.STATE_STYLE).sort(), "every state has a group");
  for (const key of M.LEGEND_GROUPS.find((g) => g.id === "waiting").keys) assert.equal(M.STATE_STYLE[key].color, M.STATE_STYLE["local-ci"].color, key);
  const colors = new Set(Object.values(M.STATE_STYLE).map((s) => s.color));
  assert.ok(colors.size <= 8, `state colors: ${[...colors]}`);
  const vm = M.buildModel(doc, A);
  const now = M.legendEntries(vm);
  const drawn = new Set(vm.nodes.filter((n) => n.kind === "role").map((n) => n.visual.key));
  assert.deepEqual(new Set(now.states.map((s) => s.key)), drawn, "only what is on screen");
  assert.ok(now.hiddenStates > 0);
  const full = M.legendEntries(vm, true);
  assert.equal(full.states.length, Object.keys(M.STATE_STYLE).length);
  assert.equal(full.hiddenStates, 0);
  assert.ok(now.edges.length <= 3 && now.edges[0].cls === "messages");
  assert.ok(!now.shapes.some(([, l]) => /claude|codex|opencode/.test(l)));
  assert.equal(new Set(Object.entries(M.EDGE_COLOR).filter(([c]) => c !== "blocked-on" && c !== "alias").map(([, v]) => v)).size, 1, "traffic is one color");
  assert.equal(M.legendEntries({ ...vm, hostColor: new Map([["host-a", "#fff"]]) }).hosts.length, 0, "one host needs no key");
});

test("a role with no work assigned goes quiet after the grace, unless it asks", () => {
  const role = (since, extra = {}, work = {}) => ({ kind: "role", id: "s:r", state: { class: "wait", event: "assignment", group: "human", since_s: since, needs_you: true, ...extra }, work });
  assert.equal(M.stateKey(role(600)), "assign");
  assert.equal(M.nodeVisual(role(600)).needsYou, true, "at first it does ask");
  assert.equal(M.stateKey(role(M.STARVED_AFTER_S)), "starved");
  const q = M.nodeVisual(role(M.STARVED_AFTER_S));
  assert.equal(q.needsYou, false);
  assert.equal(q.halo, null);
  assert.equal(q.urgency, null);
  assert.equal(M.stateKey(role(M.STARVED_AFTER_S, {}, { asks: ["ok?"] })), "assign", "an open question still counts");
  assert.equal(M.stateKey(role(M.STARVED_AFTER_S, { reasons: ["waiting-on-you"] })), "assign");
  const d = structuredClone(doc);
  const n = d.nodes.find((x) => x.id === `${A}:core`);
  n.state = { class: "wait", event: "assignment", group: "human", since_s: M.STARVED_AFTER_S + 5, needs_you: true };
  n.work = { asks: [] };
  const vm = M.buildModel(d, A);
  assert.ok(!vm.needsYou.some((r) => r.id === `${A}:core`));
  const s = vm.shoals.find((x) => x.id === A);
  assert.equal(s.starved, 1);
  assert.ok(M.cardLines(vm, M.SHOAL_CARD + A).rows.some(([k, v]) => k === "no work assigned" && v === "1"));
});

test("wait:self draws its cause, and is never its own state or a legend entry", () => {
  const role = (state, work = {}) => ({ kind: "role", id: "s:r", state: { class: "wait", event: "self", group: "self", ...state }, work });
  assert.equal(M.stateKey(role({})), "queued");
  assert.equal(M.stateKey(role({}, { asks: ["ok to merge?"] })), "ask");
  assert.equal(M.stateKey(role({ reasons: ["waiting-on-you"] })), "ask");
  assert.equal(M.stateKey(role({ reasons: ["blocked-on-question"], shoal_offline: true })), "prompt", "a question outranks offline");
  assert.equal(M.stateKey(role({ reasons: ["dead-worker"] })), "dead");
  assert.equal(M.stateKey(role({ reasons: ["parked-work"], shoal_offline: true, needs_you: true })), "held");
  assert.equal(M.nodeVisual(role({ reasons: ["parked-work"], shoal_offline: true, needs_you: true })).needsYou, false, "a held role asks nothing while you are away");
  assert.equal(M.stateKey(role({ reasons: ["dead-worker", "parked-work"], shoal_offline: true, needs_you: true })), "dead", "offline never hides a dead session");
  assert.equal(M.nodeVisual(role({ reasons: ["dead-worker"], shoal_offline: true, needs_you: true })).needsYou, true);
  assert.equal(M.nodeVisual(role({ reasons: ["waiting-on-you"], needs_you: true })).needsYou, true);
  const keys = M.legendEntries().states.map((s) => s.key);
  assert.ok(!keys.includes("self"));
  for (const k of ["queued", "held", "dead"]) assert.ok(keys.includes(k), k);
  assert.ok(M.STATE_RANK.every((k) => M.STATE_STYLE[k]), "every ranked state has a style");
  const card = M.cardLines(M.buildModel(doc, "global"), `${A}:addressing`);
  assert.ok(!card.rows.find(([k]) => k === "state")[1].includes("self"), "the raw event stays out of the card");
});

test("legend and labels: no retired relay, no writer square, no generation", () => {
  const L0 = M.legendEntries();
  assert.ok(!L0.shapes.some(([, label]) => /relay|shoal writer/.test(label)), JSON.stringify(L0.shapes));
  const vm = M.buildModel(doc, "global");
  const lay = L.layoutGraph(vm);
  const sc = S.buildScene(vm, lay, { width: 1200, height: 800, tf: S.fitScene(vm, lay, { width: 1200, height: 800 }), motion: "off" });
  for (const it of sc.items) if (it.t === "text") assert.ok(!/\br\d+\b/.test(it.text), it.text);
});

test("the middle of a shoal's circle is its status; a right-click there acts on the shoal", () => {
  const size = { width: 1200, height: 800 };
  for (const view of ["global", A]) {
    const vm = M.buildModel(doc, view);
    const lay = L.layoutGraph(vm);
    const sc = S.buildScene(vm, lay, { ...size, tf: S.fitScene(vm, lay, size), motion: "off" });
    const d = sc.discs.find((x) => x.id === A);
    assert.ok(d && d.hole > 0 && d.hole <= d.r, view);
    assert.equal(G.hitHole(sc.discs, { x: d.x, y: d.y }), A);
    assert.equal(G.hitDisc(sc.discs, { x: d.x + d.hole + 1, y: d.y }), A, "still inside the circle");
    assert.equal(G.hitHole(sc.discs, { x: d.x + d.hole + 1, y: d.y }), null);
    assert.equal(G.hitDisc(sc.discs, { x: -5000, y: -5000 }), null, "outside every circle: all shoals");
    const c = M.cardLines(vm, M.SHOAL_CARD + A);
    assert.equal(c.title, "alpha");
    assert.ok(c.rows.some(([k]) => k === "needs you") && c.rows.some(([k]) => k === "mode"));
    assert.equal(M.cardLines(vm, M.SHOAL_CARD + "nope"), null);
  }
  const g = M.buildModel(doc, "global");
  const lay = L.layoutGraph(g);
  const sc = S.buildScene(g, lay, { ...size, tf: S.fitScene(g, lay, size), motion: "off" });
  const t = sc.discs[0].title;
  assert.equal(G.hitDisc(sc.discs, { x: t.x + 1, y: t.y + 1 }), sc.discs[0].id, "the shoal's name counts too");
});

test("a role away from its shoal's home names its host in the global view", () => {
  const d = structuredClone(doc);
  const id = `${A}:core`;
  d.shoals.find((s) => s.id === A).home = "home-host";
  d.nodes.find((x) => x.id === id).host = "away-host";
  const size = { width: 1400, height: 900 };
  const labels = (view) => {
    const vm = M.buildModel(d, view);
    const lay = L.layoutGraph(vm);
    return S.buildScene(vm, lay, { ...size, tf: S.fitScene(vm, lay, size), motion: "off" }).items.filter((i) => i.t === "text").map((i) => i.text);
  };
  assert.equal(M.buildModel(d, "global").byId.get(id).awayHost, "away-host");
  assert.ok(labels("global").some((t) => t === "core @away-host"), "global: in the label");
  assert.ok(!labels(A).some((t) => t.includes("@")), "per shoal: the host bands say it");
  d.shoals.find((s) => s.id === A).home = "away-host";
  assert.equal(M.buildModel(d, "global").byId.get(id).awayHost, null, "at home: nothing to say");
});

test("a stale ledger clone is flagged, and a fresh or unknown one is not", () => {
  const d = structuredClone(doc);
  d.shoals[0].ledger_age_s = 4 * 86400;
  d.shoals[1].ledger_age_s = 30;
  const vm = M.buildModel(d, "global");
  assert.ok(M.ledgerStale(vm.shoals.find((s) => s.id === d.shoals[0].id)));
  assert.ok(!M.ledgerStale(vm.shoals.find((s) => s.id === d.shoals[1].id)));
  assert.ok(M.cardLines(vm, M.SHOAL_CARD + d.shoals[0].id).rows.some(([k, v]) => k === "ledger clone" && v.includes("4d")));
  assert.ok(!M.ledgerStale({ ledgerAge: null }));
  assert.notEqual(M.visualSignature(M.buildModel(doc, "global")), M.visualSignature(vm), "the warning redraws");
});

test("hiding: outside writers and parked roles only, and the count says how to bring them back", () => {
  const vm = M.buildModel(doc, "global");
  const ext = vm.nodes.find((x) => x.kind === "external");
  assert.equal(M.cardLines(vm, ext.id).hideable, true);
  assert.equal(M.cardLines(vm, `${A}:core`).hideable, false);
  assert.equal(M.cardLines(vm, `${B}:archive`).hideable, true, "a parked role");
  const h = M.buildModel(doc, "global", { hidden: [ext.id, 7, null] });
  assert.ok(!h.byId.has(ext.id));
  assert.equal(h.hiddenN, 1);
  assert.ok(!h.edges.some((e) => e.src === ext.id || e.dst === ext.id), "its edges go with it");
  assert.deepEqual(M.hiddenList(["a", 1, null, "b"]), ["a", "b"]);
  assert.deepEqual(M.hiddenList("x"), []);
});

test("removal: a role for good, an outside writer by its saved name, an aliased writer not at all", () => {
  const vm = M.buildModel(doc, "global");
  const exec = { kind: "exec", on: "lane-a" };
  const role = M.removeOverlay(vm, `${B}:archive`, exec);
  assert.deepEqual(role.props, { shoal: B, role: "archive", verb: "remove-role", machine: "lane-a" });
  const ext = vm.nodes.find((x) => x.kind === "external" && !x.alias_of);
  assert.deepEqual(M.removeOverlay(vm, ext.id, exec).props, { shoal: null, role: null, session: ext.label, verb: "remove-session", machine: "lane-a" });
  const aliased = vm.nodes.find((x) => x.kind === "external" && x.alias_of);
  if (aliased) assert.equal(M.removeOverlay(vm, aliased.id, exec), null);
  assert.equal(M.removeOverlay(vm, "user", exec), null);
  assert.equal(M.removeOverlay(vm, "nope", exec), null);
  assert.equal(M.removeOverlay(null, ext.id, exec), null);
  // a writer with no saved session has nothing to remove, and its card says so
  const d = structuredClone(doc);
  d.nodes.find((x) => x.id === ext.id).saved = false;
  const vm2 = M.buildModel(d, "global");
  assert.equal(M.removeOverlay(vm2, ext.id, exec), null);
  assert.ok(M.cardLines(vm2, ext.id).rows.some(([k, v]) => k === "session" && v.startsWith("none saved")));
  assert.equal(M.cardLines(vm2, ext.id).hideable, true);
  assert.ok(!M.cardLines(vm, ext.id).rows.some(([k]) => k === "session"));
});

test("a role's card says its context and whether it can restart now", () => {
  const vm = M.buildModel(doc, "global");
  const row = (id, k) => M.cardLines(vm, id).rows.find(([x]) => x === k);
  assert.ok(row(`${A}:core`, "context"));
  assert.equal(row(`${A}:core`, "restart-ready"), undefined, "mid-turn: not asked");
  assert.deepEqual(row(`${A}:addressing`, "restart-ready"), ["restart-ready", "no"]);
  const d = structuredClone(doc);
  d.nodes.find((x) => x.id === `${A}:addressing`).state.restart_ready = true;
  assert.deepEqual(M.cardLines(M.buildModel(d, "global"), `${A}:addressing`).rows.find(([x]) => x === "restart-ready"), ["restart-ready", "yes"]);
});

test("each shoal's boards reach the rail with a link and their counts", () => {
  const vm = M.buildModel(doc, "global");
  const a = vm.shoals.find((s) => s.id === A).boards;
  assert.equal(a.items[0].url, "https://github.com/users/acme/projects/2");
  assert.deepEqual(a.items[0].counts, { done: 134, open: 58, inFlight: 4, assigned: 10 });
  assert.deepEqual(a.offBoard, { inFlight: 1, assigned: 2 });
  assert.deepEqual(M.boardCells(a.items[0].counts).map((c) => c.n), [134, 58, 4, 10]);
  assert.deepEqual(M.boardCells(a.items[0].counts).map((c) => c.label), ["done", "open", "in flight", "assigned"]);
  assert.ok(M.boardCells(a.items[0].counts).every((c) => c.about.length > 0), "each cell says what it counts");
  // both views carry it
  assert.equal(M.buildModel(doc, A).shoalsInView[0].boards.items.length, 1);
  // a board this host has not read is still a link, named by its id
  const b = vm.shoals.find((s) => s.id === B).boards.items[0];
  assert.equal(b.counts, null);
  assert.equal(b.title, "acme/3");
});

test("a board's note says why it has no counts, and a bad link is dropped", () => {
  assert.equal(M.boardsOf({ home: "host-b" }, "host-a").note, "counts are read on host-b");
  assert.equal(M.boardsOf({ home: "host-a" }, "host-a").note, "no board read yet");
  assert.deepEqual(M.boardsOf({}).items, []);
  assert.deepEqual(M.boardsOf({ boards: { items: [{ id: "x", url: "javascript:alert(1)" }, { id: "y" }] } }).items, []);
});

test("the board bar fills its width and keeps a small cell visible", () => {
  const widths = (c, w) => M.boardBar(c, w).map((s) => s.w);
  const big = widths({ done: 500, open: 300, inFlight: 1, assigned: 1 }, 226);
  assert.equal(big.reduce((t, x) => t + x, 0), 226);
  assert.ok(big[2] >= 2 && big[3] >= 2);
  assert.deepEqual(widths({ done: 0, open: 0, inFlight: 0, assigned: 0 }, 226), []);
  assert.deepEqual(widths({ done: 0, open: 3, inFlight: 0, assigned: 0 }, 226), [226]);
});

test("a shoal's name: its board's numbers on hover, and the same numbers in the ring's hole", () => {
  const vm = M.buildModel(doc, "global");
  const c = M.cardLines(vm, M.BOARD_CARD + A);
  assert.equal(c.title, "alpha priorities");
  assert.deepEqual(c.boards[0].counts, { done: 134, open: 58, inFlight: 4, assigned: 10 });
  assert.ok(c.rows.some(([k, v]) => k === "off the board" && v === "+1 in flight, +2 assigned"));
  assert.ok(c.rows.some(([k, v]) => k === "read" && v === "4m ago"));
  assert.equal(M.cardLines(vm, M.SHOAL_CARD + A).boards.length, 1);
  // a board with no read here still says why
  const b = M.cardLines(vm, M.BOARD_CARD + B);
  assert.deepEqual(b.boards, []);
  assert.ok(b.rows.some(([k]) => k === "counts"));
  assert.equal(M.boardSummary(c.boards[0].counts), "134 done · 58 open · 4 in flight · 10 assigned");
  assert.equal(M.offBoardText({ inFlight: 0, assigned: 0 }), "");
  // no board: no card, and hitTitle finds the name only
  const d = structuredClone(doc);
  delete d.shoals[0].boards;
  assert.equal(M.cardLines(M.buildModel(d, "global"), M.BOARD_CARD + A), null);
  const discs = [{ id: "s", x: 0, y: 0, r: 50, title: { x: -20, y: -70, w: 40, h: 16 } }];
  assert.equal(G.hitTitle(discs, { x: 0, y: -60 }), "s");
  assert.equal(G.hitTitle(discs, { x: 0, y: 0 }), null, "the disc itself drills in");
  assert.equal(G.hitDisc(discs, { x: 0, y: 0 }), "s");
});

test("a standalone session's card says which it is and whether it runs; a blocked session's own words reach you", () => {
  const d = structuredClone(doc);
  const ext = d.nodes.find((x) => x.id === "ext:evolution");
  ext.standalone = { harness: "claude", id: "abcdef123456", state: "alive" };
  const vm = M.buildModel(d, "global");
  const row = (k) => M.cardLines(vm, ext.id).rows.find(([x]) => x === k)?.[1];
  assert.equal(row("session"), "claude abcdef123456");
  assert.equal(row("now"), "alive, between turns");
  assert.equal(row("app"), undefined);
  ext.standalone.dismissed = true;
  assert.equal(M.cardLines(M.buildModel(d, "global"), ext.id).rows.find(([x]) => x === "app")[1], "dismissed: no space of its own");
  ext.standalone.state = "unread";
  assert.equal(M.cardLines(M.buildModel(d, "global"), ext.id).rows.find(([x]) => x === "now")[1], "not read here");
  const n = d.nodes.find((x) => x.kind === "role" && x.shoal === A);
  n.state = { ...n.state, says: "reply yes to apply it" };
  n.work = { ...n.work, asks: [] };
  assert.ok(M.cardLines(M.buildModel(d, "global"), n.id).list.includes("? reply yes to apply it"));
  const r = M.needsYouList([{ ...n, state: { ...n.state, class: "wait", event: "session-blocked", needs_you: true } }]);
  assert.equal(r[0]?.text, "reply yes to apply it");
});

test("a dismissed role is quiet on the lattice, and its ask is still on its card", () => {
  const d = structuredClone(doc);
  const n = d.nodes.find((x) => x.kind === "role" && x.shoal === A);
  n.state = { ...n.state, class: "wait", event: "user-ask", needs_you: false, dismissed: true };
  n.work = { ...n.work, asks: ["ok to go?"] };
  const vm = M.buildModel(d, "global");
  const got = vm.byId.get(n.id);
  assert.equal(got.visual.key, "dismissed");
  assert.equal(got.visual.needsYou, false);
  assert.ok(!vm.needsYou.some((r) => r.id === n.id), "off the rail's list");
  assert.ok(M.cardLines(vm, n.id).list.includes("? ok to go?"));
  assert.ok(M.LEGEND_GROUPS.find((g) => g.id === "idle").keys.includes("dismissed"));
});

test("a satellite can be hovered and clicked: its card names the item, its title and what it waits on", () => {
  const d = structuredClone(doc);
  const n = d.nodes.find((x) => x.kind === "role" && x.work?.next?.length);
  n.work.next[0] = { ...n.work.next[0], title: "Make it fast", url: "https://github.com/acme/repo/issues/7" };
  const vm = M.buildModel(d, "global");
  const id = `${n.id}#${vm.byId.get(n.id).items.findIndex((x) => x.kind === "next")}`;
  const c = M.cardLines(vm, id);
  assert.equal(c.title, n.work.next[0].item);
  assert.ok(c.rows.some(([k, v]) => k === "title" && v === "Make it fast"));
  assert.ok(c.rows.some(([k]) => k === "blocked on"));
  assert.deepEqual(c.links, [{ kind: "next", text: "open it", url: "https://github.com/acme/repo/issues/7" }]);
  assert.equal(M.itemOf(vm, `${n.id}#99`), null);
  // a click opens only a web link: item urls are ledger text
  assert.equal(M.webUrl("file:///etc/passwd"), null);
  assert.equal(M.webUrl("javascript:alert(1)"), null);
  assert.equal(M.webUrl("HTTPS://github.com/x"), "HTTPS://github.com/x");
  const bad = structuredClone(d);
  bad.nodes.find((x) => x.id === n.id).work.next[0].url = "vscode://open?x";
  const bvm = M.buildModel(bad, "global");
  assert.deepEqual(M.cardLines(bvm, id).links, []);
  assert.equal(M.itemOf(vm, "nope"), null);
  // the scene gives every satellite a hit target, and a blocked next item is a ring
  const lay = L.layoutGraph(vm);
  const sc = S.buildScene(vm, lay, { width: 1000, height: 700, tf: G.identity() });
  assert.equal(sc.satHits.length, lay.sats.length);
  const blocked = lay.sats.some((s) => s.kind === "next" && s.blocker && !(s.stale && s.staleKind !== "expired"));
  assert.equal(sc.items.some((it) => it.id.startsWith("sat-ring-")), blocked);
  // a blocked next item is a ring in the board's blocked color, never the role's own tint; one past its daily re-check
  // (stale: expired) is still a blocked ring; one whose blocker cleared (resolved) is a red dot, work due
  const colors = (doc) => {
    const v = M.buildModel(doc, "global"), l = L.layoutGraph(v), s = S.buildScene(v, l, { width: 1000, height: 700, tf: G.identity() });
    const ring = s.items.filter((it) => it.id.startsWith("sat-ring-")).map((it) => JSON.stringify(it.bg));
    const fill = s.items.filter((it) => it.id.startsWith("sat-fill-") || it.id.startsWith("sat-dot-")).map((it) => JSON.stringify(it.bg));
    return { ring, fill };
  };
  const withNext = (stale, staleKind) => {
    const x = structuredClone(d), r = x.nodes.find((y) => y.id === n.id);
    r.work.next = [{ item: "acme/repo#7:fix", blocker: "upstream:gh-issue:acme/repo#8", stale, stale_kind: staleKind }];
    return x;
  };
  const magenta = M.PALETTE.magenta.toLowerCase();
  for (const [stale, kind] of [[false, null], [true, "expired"]]) {
    const { ring } = colors(withNext(stale, kind));
    assert.ok(ring.length && ring.every((c) => c.toLowerCase().includes(magenta)), `${stale}/${kind}: ${ring}`);
  }
  assert.equal(colors(withNext(true, "resolved")).ring.length, 0, "a cleared blocker is no ring");
  assert.ok(sc.satScreen.get(id), "a satellite's card has a place on screen");
  const at = sc.satScreen.get(id);
  assert.equal(G.hitNode(sc.satHits, { x: at.x + 1, y: at.y }, 2), id, "a point on the dot hits it");
});

test("replay: the day's events in order, binned by quarter hour, stepped and sought", () => {
  assert.equal(R.replayModel({}), null);
  assert.equal(R.replayModel({ replay: { from: "2026-01-02T00:00:00Z", to: "2026-01-01T00:00:00Z", events: [] } }), null);
  const ev = (seq, ts) => ({ seq, ts, src: "a", dst: "b", type: "msg", class: "msg" });
  const rm = R.replayModel({ replay: { from: "2026-01-01T00:00:00Z", to: "2026-01-02T00:00:00Z", dropped: 3,
    events: [ev(2, "2026-01-01T06:10:00Z"), ev(1, "2026-01-01T00:05:00Z"), ev(3, "2026-01-01T06:11:00Z"), ev(4, "2027-01-01T00:00:00Z"), ev(5, "bad")] } });
  assert.deepEqual(rm.events.map((e) => e.seq), [1, 2, 3], "in time order; out of the day or unreadable: left out");
  assert.equal(rm.bins.length, R.REPLAY_BINS);
  assert.equal(rm.bins[0], 1);
  assert.equal(rm.bins[24], 2, "06:10 and 06:11 share the 06:00 quarter hour");
  assert.equal(rm.max, 2);
  assert.equal(rm.dropped, 3);
  assert.deepEqual(R.replayStep(rm, rm.from, rm.from + 6 * 3600 + 600).events.map((e) => e.seq), [1, 2]);
  assert.equal(R.replayStep(rm, rm.from + 6 * 3600 + 600, rm.to).n, 1, "a step takes what is after its start");
  assert.equal(R.replayAdvance(rm) * (1000 / R.REPLAY_TICK_MS) * R.REPLAY_DAY_S, 86400, "a day in REPLAY_DAY_S");
  assert.equal(R.binOf(rm, R.binStart(rm, 24)), 24);
  assert.equal(R.clock(rm.from + 6 * 3600 + 600), "06:10Z");
  const many = { replay: { from: "2026-01-01T00:00:00Z", to: "2026-01-02T00:00:00Z", events: Array.from({ length: 40 }, (_, i) => ev(i + 1, "2026-01-01T01:00:00Z")) } };
  const st = R.replayStep(R.replayModel(many), 0, Infinity);
  assert.equal(st.n, 40);
  assert.equal(st.events.length, R.REPLAY_BURST, "a busy quarter hour is counted, not flooded");
  const own = R.replayOfDoc(doc);
  assert.ok(own && own.to === doc.ts && Array.isArray(own.events), "the fixture replays its own events");
});

test("depth: planes stacked under a tilted camera; flat is the layout as is", () => {
  assert.equal(D.camera("flat"), null);
  const lay = L.layoutGraph(global);
  assert.equal(D.projectLayout(global, lay, null), lay, "flat: untouched");
  const cam = D.camera("tilt");
  const q = D.project(cam, { x: 10, y: 20 }, 0), up = D.project(cam, { x: 10, y: 20 }, 100);
  assert.ok(Math.abs(q.y - 20 * Math.cos(cam.pitch)) < 1e-9 && up.y < q.y && up.depth > q.depth, "a higher plane is drawn higher and nearer");
  const far = D.project({ ...cam, d: 500 }, { x: 100, y: -200 }, 0), near = D.project({ ...cam, d: 500 }, { x: 100, y: 200 }, 0);
  assert.ok(far.f < 1 && near.f > 1, "in perspective, the far side is smaller and the near side larger");
  const { zOf, planes } = D.planesOf(global, lay);
  assert.equal(planes.at(-1).kind, "operator");
  assert.ok(zOf.get("user") > Math.max(...planes.filter((p) => p.kind === "shoal").map((p) => p.z)), "the operator above the shoals");
  const pl = D.projectLayout(global, lay, cam);
  assert.equal(pl.pos.size, lay.pos.size);
  assert.ok(finiteDeep([...pl.pos.values()]) && finiteDeep(pl.sats) && pl.clusters.every((c) => c.ry === 1), "global: spheres, circles at any tilt");
  assert.ok(pl.grid.length === 22 && finiteDeep(pl.grid), "a floor grid, ten lines each way plus the edges");
  assert.ok(pl.stems.some((s) => s.id === "n-user") && pl.stems.every((s) => s.y1 >= s.y0 - 1e-9), "stems drop to the floor, the operator's too");
  assert.ok([...pl.fogOf.values()].every((f) => f >= 0.55 * 0.3 - 1e-9 && f <= 1 + 1e-9), "far fades; round the back of a sphere, more");
  assert.equal(pl.order.length, global.nodes.length);
  for (let i = 1; i < pl.clusters.length; i++) assert.ok(pl.clusters[i - 1].depth <= pl.clusters[i].depth, "far to near");
  assert.ok([...pl.scaleOf.values()].every((s) => s >= 0.55 * 0.66 - 1e-9 && s <= 1.6 * 1.28 + 1e-9));
  assert.ok(Math.max(...pl.scaleOf.values()) / Math.min(...pl.scaleOf.values()) > 1.15, "perspective: sizes differ visibly with depth");
  // per shoal: the cutout sphere, each host a lune of its inner surface
  const la = L.layoutGraph(alpha);
  const pa = D.projectLayout(alpha, la, D.camera("iso"));
  assert.ok(pa.bowl && pa.bands.every((b) => b.bowl && b.a1 > b.a0), "per shoal: a bowl, its hosts as lunes");
  // the scene draws either, with no NaN, and slab edges only in depth
  for (const [vm, l] of [[global, pl], [alpha, pa]]) {
    const sc = S.buildScene(vm, l, { width: 1000, height: 700, tf: G.identity() });
    assert.ok(finiteDeep(sc.items), "no NaN in the depth scene");
    assert.ok(sc.items.some((it) => it.id.startsWith("sphere-body-") || it.id.startsWith("bowl-host-")), "a sphere (global) or a host lune (per shoal)");
    assert.ok(sc.items.some((it) => it.id === "floor-grid") && sc.items.some((it) => it.id.startsWith("stem-")), "the floor and the stems");
  }
  assert.ok(!S.buildScene(global, lay, { width: 1000, height: 700, tf: G.identity() }).items.some((it) => it.id.startsWith("disc-slab-")));
  // spheres: global depth view; the role that needs you most sits on the side facing you
  assert.ok(pl.clusters.every((c) => c.sphere && c.ry === 1), "each shoal a sphere");
  const sc2 = S.buildScene(global, pl, { width: 1000, height: 700, tf: G.identity() });
  assert.ok(sc2.items.some((it) => it.id.startsWith("sphere-rim-")) && !sc2.items.some((it) => it.id.startsWith("disc-rim-")));
  const front = D.spherePoint(cam, 0, 5);
  assert.ok(Math.abs(front.z - cam.c) < 1e-9 && Math.hypot(front.x, front.y, front.z) > 0.999, "rank 0 faces the camera");
  const backmost = D.spherePoint(cam, 4, 5);
  const toward = (u) => u.x * 0 + (u.x * cam.syaw + u.y * cam.cyaw) * cam.s + u.z * cam.c;
  assert.ok(toward(front) > toward(backmost), "later ranks are further round");
  const mk = (key, extra = {}) => ({ id: key, visual: { key, needsYou: false, stall: false, urgency: null, ...extra }, metrics: { last_write_age_s: 60 } });
  const order = [mk("queued"), mk("working"), mk("ask", { needsYou: true, urgency: 1 }), mk("local-ci"), mk("auth", { needsYou: true, urgency: 0 })]
    .sort((a, b) => { const x = D.sphereRank(a), y = D.sphereRank(b); return x[0] - y[0] || x[1] - y[1] || x[2] - y[2]; }).map((n) => n.id);
  assert.deepEqual(order, ["auth", "ask", "working", "local-ci", "queued"], "need first, then activity");
  const ranked = global.nodes.filter((n) => n.kind === "role" && n.shoal === A)
    .sort((a, b) => { const x = D.sphereRank(a), y = D.sphereRank(b); return x[0] - y[0] || x[1] - y[1] || x[2] - y[2] || (a.id < b.id ? -1 : 1); });
  const at = (n) => pl.order.findIndex((x) => x.id === n.id); // order runs far to near
  assert.ok(at(ranked[0]) > at(ranked.at(-1)), "the role that needs you most is drawn nearer than the least");
  assert.ok(pl.fogOf.get(ranked[0].id) > pl.fogOf.get(ranked.at(-1).id), "and the one round the back is fainter");
  assert.equal(D.depthFor("tilt", "off", "cpu"), "flat", "a CPU renderer at off stays flat");
  assert.equal(D.depthFor("tilt", "full", "gpu"), "tilt");
  assert.equal(D.nextDepth("iso"), "flat");
  // 2026-11-13: the lattice opens in depth (iso: the globes, and the bowl drilled into a shoal); one `d` is flat, the next
  // tilt, the next back to iso
  assert.equal(D.DEFAULT_DEPTH, "iso");
  assert.deepEqual([1, 2, 3].reduce((seq) => [...seq, D.nextDepth(seq.at(-1))], [D.DEFAULT_DEPTH]), ["iso", "flat", "tilt", "iso"]);
  const main = readFileSync(join(MOD, "main.js"), "utf8");
  assert.ok(main.includes(": DEFAULT_DEPTH;") && main.includes("d: depth (${DEPTH_CYCLE.join(\", \")}"), "the mod opens in it, and its hint lists the cycle in order");
});

test("a change on a board redraws the rail", () => {
  const before = M.visualSignature(M.buildModel(doc, "global"));
  const d = structuredClone(doc);
  d.shoals[0].boards.items[0].counts.in_flight += 1;
  assert.notEqual(M.visualSignature(M.buildModel(d, "global")), before);
});

console.log(`lattice-view: ${n} tests passed`);

test("2026-11-08: replay speeds, rates per 24 h, the edge card's 1 h / 24 h", () => {
  const rm = R.replayModel({ replay: { from: "2026-01-01T00:00:00Z", to: "2026-01-02T00:00:00Z", events: [] } });
  assert.equal(R.REPLAY_DAY_S, 32, "three times faster than 96 s");
  assert.equal(R.replayAdvance(rm) * (1000 / R.REPLAY_TICK_MS) * 32, 86400);
  assert.equal(R.replayAdvance(rm, 3.2) / R.replayAdvance(rm, 32), 10, "a picked speed");
  assert.deepEqual(R.REPLAY_SPEEDS.map((s) => s.day_s), [96, 32, 11, 3.2]);
  const e = alpha.edges.find((x) => x.n_24h > 0) ?? alpha.edges[0];
  const card = M.cardLines(alpha, e.id);
  assert.deepEqual(card.rows[0], ["1h / 24h", `${e.n_1h} / ${e.n_24h}`]);
  assert.ok(!card.rows.some(([k]) => k === "rate"));
  assert.ok(M.hostSummaries(global).every((h) => typeof h.msgs24 === "number"));
  assert.ok(M.shoalCardLines(global, A).rows.some(([k]) => k === "msgs 1h / 24h"));
});

test("2026-11-08: spheres that pop (a limb, a hot spot), front larger than back", () => {
  const cam = D.camera("iso");
  const pl = D.projectLayout(global, L.layoutGraph(global), cam);
  const sc = S.buildScene(global, pl, { width: 1000, height: 700, tf: G.identity() });
  assert.ok(sc.items.some((it) => it.id.startsWith("sphere-limb-")) && sc.items.some((it) => it.id.startsWith("sphere-spec-")));
  const ranked = global.nodes.filter((n) => n.kind === "role" && n.shoal === A)
    .sort((a, b) => { const x = D.sphereRank(a), y = D.sphereRank(b); return x[0] - y[0] || x[1] - y[1] || x[2] - y[2] || (a.id < b.id ? -1 : 1); });
  assert.ok(pl.scaleOf.get(ranked[0].id) > pl.scaleOf.get(ranked.at(-1).id) * 1.2, "the front of a sphere is clearly larger than its back");
});

test("globe lighting follows surface normals and stays inside the silhouette", () => {
  assert.ok(Math.abs(SP.lightAt(SP.LIGHT.x, SP.LIGHT.y) - 1) < 1e-9);
  assert.ok(SP.lightAt(0.7, 0.7) < 0, "the lower right is in shadow");
  const shade = SP.sphereShade("test", 0, 0, 1, "#50d090");
  assert.equal(shade.paths.length, SP.STEPS, "one contour per glass layer");
  for (let i = 0; i < shade.paths.length; i++) {
    assert.ok(shade.paths[i].cmds.length <= 8, "the native render budget needs short curved contours");
    let p0;
    for (const cmd of shade.paths[i].cmds) {
      if (cmd[0] === "M") p0 = { x: cmd[1], y: cmd[2] };
      if (cmd[0] !== "C") continue;
      const curve = { p0, c1: { x: cmd[1], y: cmd[2] }, c2: { x: cmd[3], y: cmd[4] }, p3: { x: cmd[5], y: cmd[6] } };
      for (let j = 0; j <= 20; j++) {
        const { x, y } = G.pointAt(curve, j / 20);
        assert.ok(Math.hypot(x, y) <= 1.0003, "cubic approximation stays within a subpixel of the limb");
        assert.ok(SP.lightAt(x, y) >= i / shade.paths.length - 0.015, "contours respect the light level");
      }
      p0 = curve.p3;
    }
  }
});

test("curved light contours enclose the lit cap, including the clipped limb", () => {
  const shade = SP.sphereShade("test", 0, 0, 1, "#50d090");
  const N = shade.paths.length;
  for (const level of [...new Set([0, 5, 13, 20, 28, 29, 35, 47].map((l) => Math.min(N - 1, Math.round((l * (N - 1)) / 47))))]) {
    const points = [];
    let p0;
    for (const c of shade.paths[level].cmds) {
      if (c[0] === "M") { p0 = { x: c[1], y: c[2] }; points.push(p0); }
      if (c[0] !== "C") continue;
      const curve = { p0, c1: { x: c[1], y: c[2] }, c2: { x: c[3], y: c[4] }, p3: { x: c[5], y: c[6] } };
      for (let j = 1; j <= 24; j++) points.push(G.pointAt(curve, j / 24));
      p0 = curve.p3;
    }
    for (let x = -0.95; x < 1; x += 0.1) for (let y = -0.95; y < 1; y += 0.1) {
      if (Math.hypot(x, y) >= 0.995 || Math.abs(SP.lightAt(x, y) - level / N) < 0.015) continue;
      let inside = false;
      for (let i = 0, j = points.length - 1; i < points.length; j = i++) {
        const a = points[i], b = points[j];
        if ((a.y > y) !== (b.y > y) && x < (b.x - a.x) * (y - a.y) / (b.y - a.y) + a.x) inside = !inside;
      }
      assert.equal(inside, SP.lightAt(x, y) > level / N, `light cap ${level} at ${x}, ${y}`);
    }
  }
  const moved = SP.sphereShade("test", 73, -29, 190, "#50d090");
  for (let i = 0; i < shade.paths.length; i++) for (let j = 0; j < shade.paths[i].cmds.length; j++) {
    const a = shade.paths[i].cmds[j], b = moved.paths[i].cmds[j];
    assert.equal(a[0], b[0]);
    for (let k = 1; k < a.length; k++) assert.ok(Math.abs(b[k] - ((k % 2 ? 73 : -29) + 190 * a[k])) < 1e-10);
  }
});

test("turning a globe reveals other roles without detaching them or their grid", () => {
  const base = L.layoutGraph(global);
  const a = D.projectLayout(global, base, D.camera("iso"));
  const b = D.projectLayout(global, base, D.camera("iso", Math.PI / 3));
  const first = [...a.surfaceOf.keys()][0];
  assert.ok(Math.hypot(a.pos.get(first).x - b.pos.get(first).x, a.pos.get(first).y - b.pos.get(first).y) > 1);
  assert.notEqual(a.surfaceOf.get(first).facing, b.surfaceOf.get(first).facing, "the facing changes with the camera");
  for (const lay of [a, b]) for (const c of lay.clusters) {
    for (const [id, surface] of lay.surfaceOf) if (surface.shoal === c.id) {
      // 2026-11-13: drawn where its world point projects, in perspective: within the globe's outline (drawn as the
      // orthographic circle, which the perspective silhouette of a point near the limb can pass by about a percent)
      const p = lay.pos.get(id), w = lay.world.get(id), q = D.project(lay.cam, w, w.z - lay.planes.at(-1).z / 2);
      assert.ok(Math.hypot(p.x - c.x, p.y - c.y) <= c.r * 1.02, "roles remain on the globe");
      assert.ok(Math.hypot(p.x - q.x, p.y - q.y) < 1e-9, "drawn where its world point projects");
    }
    for (const g of c.globeGrid) for (const p of gridPoints(g.cmds))
      assert.ok(Math.hypot(p.x - c.x, p.y - c.y) <= c.r * (1 + 1e-3), "the grid shares the silhouette");
  }
  const sc = S.buildScene(global, a, { width: 1000, height: 700, tf: G.identity(), motion: "off" });
  // 2026-11-14: a globe is glass and catches no shadow, and its roles cast none on the floor either
  assert.ok(!sc.items.some((x) => x.id.startsWith("contact-") || x.id.startsWith("shadow-r-")), "no role shadows");
  assert.equal(sc.animated, 0, "depth cues do not introduce animation at off");
});

test("2026-11-08: a renamed standalone seat's Remove uses its saved label", () => {
  const d = structuredClone(doc);
  d.nodes.push({ id: "ext:old-label", kind: "external", label: "new-name", seat: "old-label", saved: true, alias_of: null, state: { class: "unknown" } });
  const vm = M.buildModel(d, "global");
  assert.equal(M.removeOverlay(vm, "ext:old-label").props.session, "old-label");
  assert.equal(M.actionsOverlay(vm, "ext:old-label").props.session, "old-label", "Handoff uses the same saved seat identity");
});

// points along a path's cubics (and its moves), for checking where a curve runs
function gridPoints(cmds) {
  const out = [];
  let at = null;
  for (const c of cmds) {
    if (c[0] === "M") { at = { x: c[1], y: c[2] }; out.push(at); continue; }
    if (c[0] !== "C") continue;
    for (const t of [0.25, 0.5, 0.75, 1]) {
      const u = 1 - t, b = [u * u * u, 3 * u * u * t, 3 * u * t * t, t * t * t];
      out.push({ x: b[0] * at.x + b[1] * c[1] + b[2] * c[3] + b[3] * c[5], y: b[0] * at.y + b[1] * c[2] + b[2] * c[4] + b[3] * c[6] });
    }
    at = { x: c[5], y: c[6] };
  }
  return out;
}

const alphaOf = (hex) => parseInt(String(hex).slice(7, 9) || "ff", 16) / 255;
const cmdCount = (paths) => paths.reduce((t, p) => t + p.cmds.length, 0);
// what a stack of layers leaves of the background: 1 minus the opacity the layers add up to
const opacityOf = (colors) => 1 - colors.reduce((w, c) => w * (1 - alphaOf(c)), 1);

test("2026-11-10: glass globes, much clearer idle and a little more opaque in focus, in smooth steps", () => {
  assert.ok(SP.GLASS.idle.lit <= 0.4 && SP.GLASS.idle.body <= 0.1, "idle: mostly clear");
  assert.ok(SP.GLASS.focus.lit > SP.GLASS.idle.lit && SP.GLASS.focus.lit - SP.GLASS.idle.lit <= 0.3, "focus: a little more opaque");
  for (const focused of [false, true]) {
    const g = SP.glassOf(focused), shade = SP.sphereShade("t", 0, 0, 1, "#50d090", 1, focused);
    const layers = shade.paths.map((p) => p.bg.color);
    assert.ok(Math.abs(alphaOf(shade.body) - g.body) < 0.01, "the shadow side is the body alone");
    assert.ok(Math.abs(opacityOf([shade.body, ...layers]) - g.lit) < 0.04, "the lit pole adds up to the lit opacity");
    assert.ok(layers.every((c) => alphaOf(c) <= 7 / 255), "each step adds under 3 percent: no visible bands");
    assert.ok(cmdCount(shade.paths) <= 848 / 2, "half the command budget PR #149 left a globe");
  }
  // the color the eye sees: more tint in focus, the background alone off the globe
  const idle = SP.glassColorAt("#50d090", -0.4, -0.45), focus = SP.glassColorAt("#50d090", -0.4, -0.45, { focused: true });
  assert.ok(G.contrast(focus, "#1d2a3c") > G.contrast(idle, "#1d2a3c") && G.contrast(idle, "#1d2a3c") > 1.2);
  assert.equal(SP.glassColorAt("#50d090", 1.2, 0), "#1d2a3c");
});

test("2026-11-10: a globe in focus: the pointer on it, its middle or name, its roles, their items, an edge's ends", () => {
  const role = global.nodes.find((n) => n.kind === "role" && n.shoal === A);
  const cross = global.edges.find((e) => global.byId.get(e.src)?.shoal && global.byId.get(e.dst)?.shoal && global.byId.get(e.src).shoal !== global.byId.get(e.dst).shoal);
  assert.deepEqual([...S.focusedShoals(global, S.GLOBE + A)], [A]);
  assert.deepEqual([...S.focusedShoals(global, M.SHOAL_CARD + B)], [B]);
  assert.deepEqual([...S.focusedShoals(global, M.BOARD_CARD + A)], [A]);
  assert.deepEqual([...S.focusedShoals(global, role.id)], [A]);
  assert.deepEqual([...S.focusedShoals(global, `${role.id}#0`)], [A], "a satellite's owner");
  if (cross) assert.equal(S.focusedShoals(global, cross.id).size, 2, "an edge across shoals lifts both");
  assert.equal(S.focusedShoals(global, null).size, 0);
  assert.equal(S.focusedShoals(global, "nothing").size, 0);
  // the hovered globe draws more opaque; the other is untouched
  const pl = D.projectLayout(global, L.layoutGraph(global), D.camera("iso"));
  const layerAlpha = (sc, sid) => sc.items.filter((it) => it.id.startsWith(`sphere-lit-${sid}-`)).reduce((t, it) => t + alphaOf(it.bg.color), 0);
  const base = S.buildScene(global, pl, { width: 1000, height: 700, tf: G.identity(), motion: "off" });
  const hov = S.buildScene(global, pl, { width: 1000, height: 700, tf: G.identity(), motion: "off", hover: S.GLOBE + A });
  assert.ok(layerAlpha(hov, A) > layerAlpha(base, A) && layerAlpha(hov, B) === layerAlpha(base, B));
  assert.ok(base.discs.every((d) => d.sphere), "each globe is a disc the pointer can hover");
  // the pointer where two globes overlap: the nearer (later) one
  assert.equal(G.hitGlobe([{ id: "far", x: 0, y: 0, r: 10, sphere: true }, { id: "near", x: 5, y: 0, r: 10, sphere: true }, { id: "flat", x: 0, y: 0, r: 50 }], { x: 3, y: 0 }), "near");
  assert.equal(G.hitGlobe([{ id: "flat", x: 0, y: 0, r: 50 }], { x: 0, y: 0 }), null, "a flat disc is not a globe");
});

test("2026-12-07: the pointer on a shoal's globe, middle or name: its edges stand out, every other recedes", () => {
  // three shoals: the fixture's two, and a third with a role that writes to one of each, to you and to an outside seat
  const C = "gamma-20261101-000000", d = structuredClone(doc), r = (slug) => ({ ...structuredClone(d.nodes.find((n) => n.id === `${A}:core`)), id: `${C}:${slug}`, slug, label: slug, shoal: C });
  d.shoals.push({ ...structuredClone(d.shoals[0]), id: C });
  d.nodes.push(r("one"), r("two"));
  const msg = (src, dst, n = 1, age = 4000) => d.edges.push({ id: `${src}|${dst}|msg`, src, dst, class: "msg", n_rate: 0, n_1h: 0, n_24h: n, rate_per_h: 0, last_ts: null, last_age_s: age, shoal: C });
  const other = d.nodes.find((n) => n.kind === "external" && !n.alias_of).id, b = d.nodes.find((n) => n.kind === "role" && n.shoal === B).id;
  msg(`${C}:one`, `${C}:two`); msg(`${C}:one`, b); msg(`${A}:core`, `${C}:two`); msg(`${C}:two`, "user"); msg("user", `${C}:one`); msg(other, `${C}:one`);
  const vm = M.buildModel(d, "global"), la = L.layoutGraph(vm), size = { width: 1400, height: 860 };
  const mine = vm.edges.filter((e) => e.src.startsWith(C) || e.dst.startsWith(C));
  assert.equal(S.shoalEdges(vm, C).size, mine.length);
  assert.ok(mine.length >= 6 && mine.some((e) => e.src === "user" || e.dst === "user") && mine.some((e) => [e.src, e.dst].includes(other)), "both ways, to you and to outside seats");
  for (const [name, pl] of [["iso", D.projectLayout(vm, la, D.camera("iso", 0, null, true))], ["flat", la]]) {
    const tf = S.fitScene(vm, pl, size, { pad: 24, top: 48, kMax: 1.6 }), draw = (hover, selected = null) => S.buildScene(vm, pl, { ...size, tf, hover, selected, motion: "full" });
    const idle = draw(null), of = (sc) => sc.items.filter((it) => /^(ec|eg|ek|ea|eak)-/.test(it.id));
    const on = draw(S.GLOBE + C);
    // the same picture for its middle and its name, and for its pinned card with the pointer elsewhere
    for (const id of [M.SHOAL_CARD + C, M.BOARD_CARD + C]) assert.deepEqual(of(draw(id)), of(on), `${name}: ${id}`);
    assert.deepEqual(of(draw(null, M.SHOAL_CARD + C)), of(on));
    // per edge, its core stroke in each scene: found by the curve it draws
    const core = (sc, e) => {
      const c = sc.edgeHits.find((x) => x.id === e.id).c, at = (cmds) => cmds.some((q, i) => q[0] === "M" && q[1] === c.p0.x && q[2] === c.p0.y && cmds[i + 1][5] === c.p3.x);
      const it = sc.items.find((x) => x.id.startsWith("ec-") && at(x.cmds));
      return { width: it.width, alpha: alphaOf(it.bg.color) };
    };
    for (const e of vm.edges) {
      const was = core(idle, e), now = core(on, e);
      if (S.shoalEdges(vm, C).has(e.id)) assert.ok(now.width >= was.width + 0.6 && now.alpha >= Math.min(0.99, was.alpha + 0.2), `${name}: ${e.id} stands out: ${JSON.stringify([was, now])}`);
      else assert.ok(now.alpha <= 0.13 && now.width <= was.width, `${name}: ${e.id} recedes: ${JSON.stringify([was, now])}`);
    }
    // no dots march on a faded edge; nodes and their labels are as they were
    assert.ok(on.items.filter((it) => it.id.startsWith("dot-")).every((it) => [...S.shoalEdges(vm, C)].some((id) => it.id.startsWith(`dot-${id}-`))));
    assert.deepEqual(on.items.filter((it) => it.id.startsWith("body-")), idle.items.filter((it) => it.id.startsWith("body-")));
    // a role's hover and an edge's are as before: theirs alone, at their own weight
    const role = `${C}:two`, hovered = draw(role), e0 = mine.find((e) => e.src === role || e.dst === role), e1 = mine.find((e) => e.src !== role && e.dst !== role);
    assert.deepEqual(core(hovered, e0), core(idle, e0));
    assert.ok(core(hovered, e1).alpha <= 0.13);
    assert.deepEqual(core(draw(e1.id), e1), core(idle, e1));
    const cmds = (sc) => cmdCount(sc.items.filter((it) => it.t === "path"));
    assert.ok(cmds(on) <= cmds(idle) + 2 * vm.edges.length, `${name}: ${cmds(on)} path commands, ${cmds(idle)} idle`);
  }
  // a shoal's own view has one shoal: no edge of it fades
  assert.equal(S.shoalFocus(alpha, M.SHOAL_CARD + A), null);
  // globes drawn one over the other: the front one is what the pointer is on, its middle and the rest of it
  const discs = [{ id: "far", x: 0, y: 0, r: 50, hole: 25, sphere: true }, { id: "near", x: 45, y: 0, r: 50, hole: 25, sphere: true }];
  const p = { x: 5, y: 0 };
  assert.deepEqual([G.hitGlobe(discs, p), G.hitHole(discs, p), G.hitDisc(discs, p)], ["near", null, "near"]);
  assert.equal(G.hitHole(discs, { x: -10, y: 0 }), "far");
  // leaving for empty canvas waits a moment, so the way from a globe to its name does not flash every edge
  const body = readFileSync(join(MOD, "main.js"), "utf8").match(/\n  setHover\(id, cx\) \{\n([\s\S]*?)\n  \}\n/)[1];
  const setHover = new Function("id", "cx", "shoalFocus", "HOVER_LEAVE_MS", body);
  const timers = [], notes = [], view = { vm, hover: S.GLOBE + C }, cx = { notify: () => notes.push(1), timer: { after: (ms, f) => timers.push([ms, f]) } };
  const on = (id) => setHover.call(view, id, cx, S.shoalFocus, 140);
  on(null); on(null);
  assert.deepEqual([view.hover, timers.length, notes.length], [S.GLOBE + C, 1, 0], "still in focus, one wait however far the pointer goes");
  on(M.BOARD_CARD + C);
  timers[0][1](cx);
  assert.deepEqual([view.hover, notes.length], [M.BOARD_CARD + C, 1], "on its name in time: one change");
  on(null); timers[1][1](cx);
  assert.deepEqual([view.hover, notes.length], [null, 2], "then let go, once");
  view.hover = `${C}:one`; on(null);
  assert.deepEqual([view.hover, timers.length], [null, 2], "a role's hover ends at once, as before");
});

test("2026-11-10: a label on a globe or in the bowl gets the ink that reads there, idle or in focus", () => {
  assert.equal(G.readableInk("#ffffff"), G.INK_DARK);
  assert.equal(G.readableInk("#0a0f18"), G.INK_LIGHT);
  assert.ok(G.contrast(G.readableInk("#7a8a70"), "#7a8a70") >= 4.5, "a mid surface still gets 4.5:1");
  const accent = G.readableInk("#d0d0d0", "#ff4f9a");
  assert.ok(G.contrast(accent, "#d0d0d0") >= 3 && accent !== G.INK_DARK, "a needs-you label keeps its hue");
  const cases = [
    [global, D.projectLayout(global, L.layoutGraph(global), D.camera("iso")), null],
    [global, D.projectLayout(global, L.layoutGraph(global), D.camera("iso")), S.GLOBE + A],
    [alpha, D.projectLayout(alpha, L.layoutGraph(alpha), D.camera("tilt")), null],
  ];
  for (const [vm, lay, hover] of cases) {
    const tf = S.fitScene(vm, lay, { width: 1100, height: 800 });
    const sc = S.buildScene(vm, lay, { width: 1100, height: 800, tf, hover, motion: "off" });
    const surf = [];
    for (const c of lay.clusters) {
      const p = G.toScreen(tf, c), r = c.r * tf.k;
      if (c.sphere) surf.push({ kind: "globe", x: p.x, y: p.y, r, tint: c.tint, fog: 0.72 + 0.28 * (c.fog ?? 1), focused: S.focusedShoals(vm, hover).has(c.id) });
      if (c.bowl) surf.push({ kind: "bowl", x: p.x, y: p.y, r, frame: lay.bowl.frame, bands: lay.bands });
    }
    let on = 0;
    for (const it of sc.items.filter((x) => x.id.startsWith("label-") && vm.byId.get(x.id.slice(6))?.kind === "role")) {
      const under = S.surfaceUnder(surf, it.x + it.w / 2 - 5, it.y + it.h / 2);
      if (!under) continue;
      on++;
      if (vm.byId.get(it.id.slice(6)).visual.needsYou) continue;
      assert.ok(G.contrast(it.color.slice(0, 7), under) >= 4.5, `${it.text} reads on its surface`);
    }
    assert.ok(on >= 3, "labels sit on the surfaces");
  }
});

test("2026-11-10: per shoal in depth, the cutout sphere: you at its middle, a lune per host, its roles on it", () => {
  const la = L.layoutGraph(alpha);
  assert.ok(D.bowlTilt(D.camera("iso")) === D.BOWL_HOME_TILT && D.bowlTilt(D.camera("tilt")) === D.BOWL_HOME_TILT, "both presets open the bowl at the same view");
  for (const cam of [D.camera("tilt"), D.camera("iso"), D.camera("iso", Math.PI / 3), D.camera("tilt", -Math.PI / 4)]) {
    const pa = D.projectLayout(alpha, la, cam), fr = pa.bowl.frame, Rs = pa.bowl.R;
    assert.ok(Math.abs(fr.alpha - D.bowlTilt(cam)) < 1e-12 && pa.clusters[0].bowl && pa.clusters[0].r === Rs);
    const user = alpha.nodes.find((n) => n.kind === "user");
    const yu = SP.bowlProject(fr, D.bowlYou(fr)), yp = pa.pos.get(user.id);
    assert.ok(Math.hypot(yp.x - Rs * yu.x, yp.y - Rs * yu.y) < 1e-9 && pa.bowl.you.z > 0, "you up the axis from the middle, toward the camera");
    const hosts = [...new Set(alpha.nodes.filter((n) => n.kind === "role").map((n) => n.host ?? "?"))].sort();
    assert.deepEqual(pa.bands.map((b) => b.host).sort(), hosts, "one lune per host");
    const TAU = 2 * Math.PI;
    const lunes = [...pa.bands].sort((a, b) => a.a0 - b.a0);
    for (let i = 1; i < lunes.length; i++) assert.ok(Math.abs(lunes[i].a0 - lunes[i - 1].a1) < 1e-9, "lunes meet: no overlap, no gap");
    assert.ok(Math.abs(lunes.at(-1).a1 - lunes[0].a0 - TAU) < 1e-9, "and close the turn");
    for (const n of alpha.nodes.filter((x) => x.kind === "role")) {
      const s = pa.surfaceOf.get(n.id), p = pa.pos.get(n.id), b = pa.bands.find((x) => x.host === n.host);
      assert.equal(s.host, n.host, `${n.label} on its own host's lune`);
      assert.ok(s.phi >= b.a0 - 1e-9 && s.phi <= b.a1 + 1e-9, `${n.label} inside its lune's azimuths`);
      const u = SP.bowlPoint(fr, s.theta, s.phi);
      // drawn where its world point projects: the middle of the ball sitting on the surface there, its radius in from
      // it (2026-11-13: its surface point before, which is not where its shadow or its edges were cast from)
      const w = pa.world.get(n.id), q = SP.bowlProject(fr, w), rw = 1 - Math.hypot(w.x, w.y, w.z);
      assert.ok(Math.hypot(w.x - (1 - rw) * u.x, w.y - (1 - rw) * u.y, w.z - (1 - rw) * u.z) < 1e-9 && rw > 0.02 && rw < 0.12, "a ball on the inner surface");
      // (below the rim: the far wall rises past the equator, BOWL_FAR_EXTRA, and a role may sit up it)
      assert.ok(Math.hypot(p.x - Rs * q.x, p.y - Rs * q.y) < 1e-9 && s.theta < SP.rimTheta(fr, s.phi), "on the inner surface, in perspective");
      assert.ok(SP.bowlSeen(fr, u) <= 1.005 && SP.bowlKept(fr, u) && SP.rimNorm(fr, q) <= D.BOWL_VIEW + 0.03, "on the inside, seen through the rim");
      // behind the middle by BOWL_BEHIND, or seen far round the side (the opening view since 2026-11-13) no further forward
      // than bowlNearest lets it, and well behind you
      assert.ok(u.z <= D.bowlNearest(fr) + 5e-3 && u.z <= pa.bowl.you.z - 0.2, `${n.label} sits behind you`);
      // the lune seen under its middle is its host's (its edge's margin from the lines: the 2026-12-07 test below)
      const seen = SP.bowlSurfaceAt(fr, p.x / Rs, p.y / Rs);
      assert.equal(S.bowlHostAt(fr, pa.bands, p.x / Rs, p.y / Rs)?.host, n.host, "the lune under it is its host's");
      assert.ok(seen && Math.acos(Math.min(1, u.x * seen.x + u.y * seen.y + u.z * seen.z)) < 3 * rw, "and the wall seen under its middle is within its ball of where it sits");
      assert.ok(pa.order.indexOf(n) < pa.order.indexOf(user), "you are drawn nearer than every role");
    }
    for (const n of alpha.nodes.filter((x) => x.kind === "external" || x.kind === "writer")) {
      const q = pa.pos.get(n.id);
      assert.ok(SP.rimNorm(fr, { x: q.x / Rs, y: q.y / Rs }) > 1.15, `outside seats outside the rim: ${n.label}`);
    }
    for (const t of pa.tethers.filter((x) => x.to)) assert.equal(S.bowlHostAt(fr, pa.bands, t.to.x / Rs, t.to.y / Rs)?.host, t.host, "a CI tether ends on its host's lune");
    // the scene: a lune per host in its own color, the near wall, the cut edge; no stacked host slabs
    const sc = S.buildScene(alpha, pa, { width: 1000, height: 700, tf: G.identity(), motion: "off" });
    assert.ok(finiteDeep(sc.items));
    const washes = sc.items.filter((it) => it.id.startsWith("bowl-host-") && it.fill);
    assert.equal(washes.length, hosts.length);
    assert.equal(new Set(washes.map((it) => it.bg.color)).size, hosts.length, "each host its own color");
    assert.ok(["bowl-in", "bowl-lip", "bowl-grid"].every((id) => sc.items.some((it) => it.id === id)));
    assert.ok(["bowl-lip-face", "bowl-lip-out", "bowl-shell", "bowl-rings", "bowl-shade-0"].every((id) => sc.items.some((it) => it.id === id)), "the opening: a lip, the near wall's outside, rings, the lip's shade");
    assert.ok(!sc.items.some((it) => it.id.startsWith("band-slab-") || it.id.startsWith("band-rim-")));
    // the outline: every lune stays inside the sphere's silhouette, and the whole bowl is a small part of the budget
    for (const b of pa.bands) {
      let p0;
      for (const c of SP.luneCmds(fr, 0, 0, 1, b.a0, b.a1)) {
        if (c[0] === "M") p0 = { x: c[1], y: c[2] };
        if (c[0] !== "C") continue;
        const curve = { p0, c1: { x: c[1], y: c[2] }, c2: { x: c[3], y: c[4] }, p3: { x: c[5], y: c[6] } };
        for (let j = 0; j <= 16; j++) { const q = G.pointAt(curve, j / 16); assert.ok(SP.rimNorm(fr, q) <= 1.002, "inside the rim"); }
        p0 = curve.p3;
      }
    }
    // the bowl (48 faint glow layers, the most of it) stays under half of one globe's 970 or so
    assert.ok(cmdCount(sc.items.filter((it) => it.t === "path" && it.id.startsWith("bowl-") && !it.id.startsWith("bowl-shadow-"))) <= 500, "the bowl costs a fraction of one globe");
  }
  // a lune's outline is exact: the rim, where each meridian meets the cut, projects to the rim ellipse
  const fr = SP.bowlFrame(0.4);
  for (const phi of [0, 1, 2.5, 4]) {
    const u = SP.bowlPoint(fr, SP.rimTheta(fr, phi), phi);
    assert.ok(Math.abs(SP.bowlSeen(fr, u) - 1) < 1e-9 && Math.abs(u.x * fr.cut.n.x + u.y * fr.cut.n.y + u.z * fr.cut.n.z - fr.cut.h) < 1e-12);
    const e = SP.rimCmds(fr, 0, 0, 1);
    assert.ok(Math.abs(SP.rimNorm(fr, { x: e[0][1], y: e[0][2] }) - 1) < 1e-9, "the drawn rim is the rim");
  }
  assert.ok(SP.bowlReach(fr, Math.PI / 2) < SP.bowlReach(fr, -Math.PI / 2), "less is reached on the near side, where the cut is lower");
  assert.ok(D.bowlTheta(fr, 0, 0, 5) !== D.bowlTheta(fr, 0, 1, 5) && D.bowlTheta(fr, 0, 0, 2) === D.bowlTheta(fr, 0, 1, 2), "two rows from four roles");
});

test("2026-11-10: depth edges get a dark casing and a little more core; flat edges are as they were", () => {
  const cold = { tier: "cold", core: 0.9, coreAlpha: 0.32 }, fade = { tier: "fade", core: 0.8, coreAlpha: 0.1 };
  assert.ok(S.edgeCasing(cold).coreAlpha > cold.coreAlpha && S.edgeCasing(cold).width > cold.core && S.edgeCasing(cold).alpha > 0);
  assert.equal(S.edgeCasing(fade).coreAlpha, fade.coreAlpha, "a faded edge stays faded");
  assert.ok(S.edgeCasing(fade).alpha < S.edgeCasing(cold).alpha);
  const flat = S.buildScene(global, L.layoutGraph(global), { width: 1000, height: 700, tf: G.identity(), motion: "off" });
  assert.ok(!flat.items.some((it) => it.id.startsWith("ek-") || it.id.startsWith("eak-")));
  const deep = S.buildScene(global, D.projectLayout(global, L.layoutGraph(global), D.camera("tilt")), { width: 1000, height: 700, tf: G.identity(), motion: "off" });
  const cores = deep.items.filter((it) => it.id.startsWith("ec-")), casings = deep.items.filter((it) => it.id.startsWith("ek-"));
  assert.equal(casings.length, cores.length, "one casing per core");
  assert.ok(deep.items.findIndex((it) => it.id.startsWith("ek-")) < deep.items.findIndex((it) => it.id.startsWith("ec-")), "under the core");
});

// conjugate coordinates of d in the ellipse with semi-axes a, b: |w| > 1 is outside it
const ellipseNorm = (a, b, d) => {
  const det = a.x * b.y - a.y * b.x;
  return Math.hypot((d.x * b.y - d.y * b.x) / det, (a.x * d.y - a.y * d.x) / det);
};
const globeCams = [D.camera("iso"), D.camera("tilt"), D.camera("iso", Math.PI / 3), D.camera("tilt", -Math.PI / 4)];

test("2026-11-13: one light: a point above the scene, fixed in the world; the globes are shaded from it, every floor shadow is its ray through the caster", () => {
  const base = L.layoutGraph(global);
  const lights = [];
  for (const cam of [...globeCams, D.camera("tilt", 0, { x: 0.7, y: 0.3 })]) {
    const pl = D.projectLayout(global, base, cam), Lp = pl.light, top = pl.planes.at(-1).z;
    lights.push(Lp);
    assert.ok(Lp.z > top + 1000, "high over the top plane");
    // each globe is shaded from the way to the light from its middle, as this camera sees it
    const planeZ = new Map(pl.planes.map((p) => [p.id, p.z]));
    for (const c of base.clusters) {
      const g = pl.clusters.find((x) => x.id === c.id), want = D.lightFrom(cam, Lp, { x: c.x, y: c.y, z: planeZ.get(c.id) });
      assert.ok(Math.hypot(g.light.x - want.x, g.light.y - want.y, g.light.z - want.z) < 1e-12 && Math.abs(Math.hypot(g.light.x, g.light.y, g.light.z) - 1) < 1e-9, `${c.id}: lit from the light`);
      // turned round, the camera may face the light (a globe lit from behind); at a preset it is up, left and in front
      if (cam.orbit.x === 0 && cam.yaw === D.CAMERAS[cam.name].yaw) assert.ok(g.light.x < 0 && g.light.y < 0 && g.light.z > 0, `${c.id}: up and to the left at a preset`);
    }
    // castShadow: the shadow's middle is on the ray from the light through the ball's middle, at the floor
    const P = (p, zz) => D.project(pl.cam, p, zz - top / 2);
    for (const [p, z] of [[{ x: 40, y: -30 }, 100], [{ x: -300, y: 120 }, 500]]) {
      const s = D.castShadow(P, Lp, p, z, 50, pl.floorZ), q = { x: p.x, y: p.y, z }, at = { ...s.at, z: pl.floorZ };
      const u = { x: q.x - Lp.x, y: q.y - Lp.y, z: q.z - Lp.z }, w = { x: at.x - Lp.x, y: at.y - Lp.y, z: at.z - Lp.z };
      const cr = Math.hypot(u.y * w.z - u.z * w.y, u.z * w.x - u.x * w.z, u.x * w.y - u.y * w.x) / (Math.hypot(u.x, u.y, u.z) * Math.hypot(w.x, w.y, w.z));
      assert.ok(cr < 1e-9 && u.x * w.x + u.y * w.y + u.z * w.z > 0, "on the ray, past the ball");
      const sp = P(s.at, pl.floorZ);
      assert.ok(Math.hypot(sp.x - s.x, sp.y - s.y) < 1e-9, "drawn there");
    }
    const lo = D.castShadow(P, Lp, { x: 0, y: 0 }, 0, 50, pl.floorZ), hi = D.castShadow(P, Lp, { x: 0, y: 0 }, 400, 50, pl.floorZ);
    assert.ok(hi.soft > lo.soft && hi.peak < lo.peak, "higher: a softer, paler shadow");
  }
  // the light does not move with the camera
  for (const Lp of lights) assert.ok(Math.hypot(Lp.x - lights[0].x, Lp.y - lights[0].y, Lp.z - lights[0].z) < 1e-9, "fixed in the world");
});

test("2026-11-13: the globes', your and the edges' shadows point the same way from their casters, where the ray meets the floor", () => {
  const base = L.layoutGraph(global), user = global.nodes.find((n) => n.kind === "user");
  for (const cam of globeCams) {
    const pl = D.projectLayout(global, base, cam), Lp = pl.light;
    const top = pl.planes.at(-1).z, P = (p, zz) => D.project(pl.cam, p, zz - top / 2);
    const planeZ = new Map(pl.planes.map((p) => [p.id, p.z]));
    // each caster's world middle and where its shadow is: [caster {x, y, z}, shadow middle on the floor (a plane point)]
    const casts = [];
    for (const c of base.clusters) {
      const zc = planeZ.get(c.id), sh = pl.stems.find((s) => s.id === `c-${c.id}`).shadow;
      assert.ok(pl.floorZ < zc - c.r * 0.92, `${c.id}: the floor is below the globe`);
      const g = D.floorCast(Lp, { x: c.x, y: c.y, z: zc }, pl.floorZ), sp = P(g, pl.floorZ);
      assert.ok(Math.hypot(sp.x - sh.x, sp.y - sh.y) < 1e-6, `${c.id}: its shadow is the ray's`);
      // it does not swallow its globe: the globe's middle (where its world point projects; the globe is drawn about its
      // silhouette's middle, a few px out from it) is outside the shadow, and from the presets outside even its soft edge
      const g0 = pl.clusters.find((x) => x.id === c.id), qm = P(c, zc), rho = ellipseNorm(sh.a, sh.b, { x: qm.x - sh.x, y: qm.y - sh.y });
      assert.ok(rho > 1, `${c.id}: its middle is outside its shadow`);
      assert.ok(Math.hypot(g0.x - qm.x, g0.y - qm.y) < 0.05 * g0.r, `${c.id}: drawn about its silhouette's middle, near its own`);
      if (cam.yaw === D.CAMERAS[cam.name].yaw) assert.ok(rho > 1 + sh.soft, `${c.id}: and clear of its soft edge`);
      casts.push([{ x: c.x, y: c.y, z: zc }, g]);
    }
    // you: hovering near the floor; your stem's shadow is the ray's through your world point
    const you = pl.world.get(user.id), yz = you.z, ysh = pl.stems.find((s) => s.id === `n-${user.id}`).shadow;
    const yg = D.floorCast(Lp, { x: you.x, y: you.y, z: yz }, pl.floorZ), ysp = P(yg, pl.floorZ);
    assert.ok(Math.hypot(ysp.x - ysh.x, ysp.y - ysh.y) < 1e-6, "your shadow is the ray's through you");
    assert.ok(Math.hypot(pl.shadowOf.get(user.id).x - ysh.x, pl.shadowOf.get(user.id).y - ysh.y) < 1e-6, "and your edges' shadows start there");
    casts.push([{ x: you.x, y: you.y, z: yz }, yg]);
    // an edge's end on a globe: its shadow falls on screen the way its globe's does
    const e = global.edges.find((x) => pl.surfaceOf.has(x.dst) && pl.shadowOf.has(x.src));
    const role = pl.shadowOf.get(e.dst), g0 = pl.clusters.find((c) => c.id === pl.surfaceOf.get(e.dst).shoal), gs = pl.stems.find((s) => s.id === `c-${g0.id}`).shadow;
    const rl = Math.hypot(role.dx, role.dy), gl = Math.hypot(gs.x - g0.x, gs.y - g0.y);
    assert.ok((role.dx * (gs.x - g0.x) + role.dy * (gs.y - g0.y)) / (rl * gl) > 0.8, "an edge's end: its shadow falls the way its globe's does");
    // in the world, every shadow lies away from the light along its caster's ray; seen from above, they all point the
    // same way (the light is far, so its rays spread only a little)
    const ways = [];
    for (const [q, g] of casts) {
      if (!q) continue;
      const dx = g.x - q.x, dy = g.y - q.y;
      assert.ok(dx * (q.x - Lp.x) + dy * (q.y - Lp.y) > 0, "away from the light");
      ways.push(Math.atan2(dy, dx));
    }
    const lw = Math.atan2(-D.LIGHT_WORLD.y, -D.LIGHT_WORLD.x);
    for (const w of ways) assert.ok(Math.cos(w - lw) > 0.9, `the same way: ${(w - lw).toFixed(2)} rad off the light's`);
    // and on screen at the presets: down and to the right of what casts them
    if (cam.yaw === D.CAMERAS[cam.name].yaw && !cam.orbit.x) {
      for (const c of pl.clusters) { const sh = pl.stems.find((s) => s.id === `c-${c.id}`).shadow; assert.ok(sh.x > c.x && sh.y > c.y, `${c.id}: down and right`); }
      const yp = pl.pos.get(user.id);
      assert.ok(ysh.x > yp.x && ysh.y > yp.y, "your shadow: down and right of you");
    }
    // 2026-11-14: the scene draws no edge's shadow
    const sc = S.buildScene(global, pl, { width: 1000, height: 700, tf: G.identity(), motion: "off" });
    assert.ok(!sc.items.some((it) => it.id.startsWith("edge-shadow")) && !sc.edgeShadows.length, "no edge shadows");
  }
});

test("2026-11-13: a shadow's falloff is smooth as drawn in 8 bits: even steps, no ring, darkest in the middle", () => {
  const ink = SP.rgb8(SP.SHADOW_INK), under = SP.rgb8(SP.SHADOW_UNDER);
  const luma = (c) => 0.2126 * c[0] + 0.7152 * c[1] + 0.0722 * c[2];
  for (const [peak, soft] of [[0.6, 0.3], [0.5, 0.45], [0.34, 0.3], [0.62, 0.4]]) {
    const layers = SP.shadowLayers(peak, soft), n = SP.shadowSteps(peak, soft);
    assert.ok(n === Math.ceil(peak / SP.SHADOW_STEP - 1e-9) && layers.length >= n - 3 && layers.length <= n, `${peak}: a layer per step (${layers.length})`);
    assert.ok(layers[0].s <= 1 + soft && layers[0].s > 1 + soft * 0.7 && layers.every((l, i) => i === 0 || l.s < layers[i - 1].s), "nested, from the soft edge in");
    // drawn as GPUI's 8-bit target stores it, every layer moves the color (none stalls), each by about the same step, and
    // the middle comes out at the shadow's darkest
    let c = under;
    const steps = [];
    for (const l of layers) {
      const A = Math.round(l.alpha * 255), d = SP.blend8(c, ink, A);
      assert.ok(Math.abs(A - l.alpha * 255) < 1e-9 && d.some((v, i) => v !== c[i]), "8-bit alphas, each one changing the color");
      steps.push(luma(c) - luma(d));
      c = d;
    }
    const range = luma(under) - luma(ink), ideal = luma(under) - range * SP.shadowAt(0, peak, soft);
    assert.ok(Math.max(...steps) <= 0.04 * range, `${peak}: no step over 4 percent of the way to the ink (${Math.max(...steps).toFixed(2)} of ${range.toFixed(0)})`);
    assert.ok(Math.abs(luma(c) - ideal) <= 0.6, `${peak}: the middle at its darkest (${luma(c).toFixed(1)}, ${ideal.toFixed(1)})`);
  }
  assert.ok(SP.shadowAt(1.3, 0.6, 0.3) === 0 && SP.shadowAt(0.5, 0.6, 0.3) > SP.shadowAt(1, 0.6, 0.3), "it fades out by the soft edge");
  // a small shadow takes fewer layers: no band under SHADOW_BAND_PX wide
  assert.ok(SP.shadowSteps(0.6, 0.3, 10) === Math.ceil((1.3 * 10) / SP.SHADOW_BAND_PX) && SP.shadowSteps(0.6, 0.3, 1) === 3 && SP.shadowSteps(0.6, 0.3, 500) === SP.shadowSteps(0.6, 0.3));
  // over a darker floor (a role's shadow in its globe's) the alphas are solved for that, and still none stalls
  const dark = SP.shadowLayers(0.5, 0.4, 12, "#131b29");
  let c = SP.rgb8("#131b29");
  for (const l of dark) { const d = SP.blend8(c, ink, Math.round(l.alpha * 255)); assert.ok(d.some((v, i) => v !== c[i])); c = d; }
  // in the scene: each globe's shadow a full stack of two-arc ellipses (four commands each), on the floor under its globe
  const pl = D.projectLayout(global, L.layoutGraph(global), D.camera("iso"));
  const sc = S.buildScene(global, pl, { width: 1000, height: 700, tf: G.identity(), motion: "off" });
  for (const c of pl.clusters) {
    const sh = sc.items.filter((it) => it.id.startsWith(`shadow-c-${c.id}-`)), st = pl.stems.find((s) => s.id === `c-${c.id}`).shadow;
    assert.ok(sh.length >= SP.shadowSteps(st.peak, st.soft) - 3 && sh.every((it) => it.cmds.length === 4 && it.cmds.filter((k) => k[0] === "A").length === 2), "a globe's shadow: fine steps, two arcs each");
    assert.ok(sc.items.indexOf(sh.at(-1)) < sc.items.findIndex((it) => it.id === `sphere-body-${c.id}`), "on the floor, under the globe");
  }
  // an arc ellipse is the conjugate one it stands for: its ends on it, its radii its principal semi-axes
  const a = { x: 30, y: 12 }, b = { x: -8, y: 20 }, e = G.ellipseArcCmds(5, 7, a, b), [, rx, ry, rot] = e[1];
  const norm = (x, y) => ellipseNorm(a, b, { x: x - 5, y: y - 7 });
  assert.ok(Math.abs(norm(e[0][1], e[0][2]) - 1) < 1e-9 && Math.abs(norm(e[1][6], e[1][7]) - 1) < 1e-9 && Math.abs(rx * ry - Math.abs(a.x * b.y - a.y * b.x)) < 1e-6);
  const t = (rot * Math.PI) / 180, side = { x: 5 - ry * Math.sin(t), y: 7 + ry * Math.cos(t) };
  assert.ok(Math.abs(norm(side.x, side.y) - 1) < 1e-9, "turned by its rotation, in degrees");
});

test("2026-11-13: every shadow is the one light's: a globe's, a seat's, a role's and an edge end's fall the same way", () => {
  const base = L.layoutGraph(global);
  for (const cam of [D.camera("iso"), D.camera("tilt")]) {
    const pl = D.projectLayout(global, base, cam);
    const sc = S.buildScene(global, pl, { width: 1000, height: 700, tf: G.identity(), motion: "off" });
    // the screen offset from each caster, as drawn, to its shadow's middle
    const ways = [];
    const way = (what, from, to) => { const dx = to.x - from.x, dy = to.y - from.y; assert.ok(Math.hypot(dx, dy) > 5, `${what}: cast aside`); ways.push([what, Math.atan2(dy, dx)]); };
    const g = pl.clusters[0], gs = pl.stems.find((s) => s.id === `c-${g.id}`).shadow;
    way("a globe", g, gs);
    const seat = global.nodes.find((n) => n.kind === "external" && pl.stems.some((s) => s.id === `n-${n.id}`));
    way("a seat", pl.pos.get(seat.id), pl.stems.find((s) => s.id === `n-${seat.id}`).shadow);
    const role = global.nodes.find((n) => n.kind === "role" && n.shoal === g.id), rs = pl.casts.find((c) => c.id === `r-${role.id}`).shadow;
    way("a role", pl.pos.get(role.id), rs);
    // 2026-11-14: the role's and the seat's shadows are not drawn (the geometry stays, for your edges' and the globes')
    assert.ok(!sc.items.some((it) => it.id.startsWith(`shadow-r-${role.id}-`) || it.id.startsWith(`shadow-n-${seat.id}-`)), "no role or seat shadow drawn");
    const so = pl.shadowOf.get(role.id);
    assert.ok(Math.hypot(so.x - rs.x, so.y - rs.y) < 1e-6, "its edges' shadows end where its own shadow is");
    const e = global.edges.find((x) => pl.surfaceOf.has(x.dst) && pl.pos.has(x.src)), end = pl.shadowOf.get(e.dst);
    way("an edge end", pl.pos.get(e.dst), { x: pl.pos.get(e.dst).x + end.dx, y: pl.pos.get(e.dst).y + end.dy });
    // all within 35 degrees of each other (a point light, and perspective, spread them a little), down and to the right
    for (const [w0, a0] of ways) for (const [w1, a1] of ways) assert.ok(Math.cos(a0 - a1) > Math.cos((35 * Math.PI) / 180), `${cam.name}: ${w0} and ${w1} agree`);
    for (const [w, a] of ways) assert.ok(Math.cos(a) > 0 && Math.sin(a) > 0, `${cam.name}: ${w}'s shadow down and to the right`);
    // and each casting stem's own shadow (a globe's, a band's, yours) runs from its foot to its caster's shadow
    const poles = sc.items.find((it) => it.id === "stem-shadows"), you = global.nodes.find((n) => n.kind === "user");
    for (const st of pl.stems.filter((x) => !x.id.startsWith("n-") || x.id === `n-${you.id}`)) assert.ok(poles.cmds.some((k, i) => k[0] === "M" && Math.hypot(k[1] - st.x1, k[2] - st.y1) < 1e-6
      && Math.hypot(poles.cmds[i + 1][1] - st.shadow.x, poles.cmds[i + 1][2] - st.shadow.y) < 1e-6), `${st.id}: its stem's shadow`);
  }
});

test("2026-11-11: a globe's name is larger and clear above its globe and the roles on its top", () => {
  for (const cam of globeCams) {
    const lay = D.projectLayout(global, L.layoutGraph(global), cam);
    const tf = S.fitScene(global, lay, { width: 1100, height: 800 });
    const sc = S.buildScene(global, lay, { width: 1100, height: 800, tf, motion: "off" });
    for (const c of lay.clusters) {
      const p = G.toScreen(tf, c), r = c.r * tf.k;
      const name = sc.items.find((it) => it.id === `disc-label-${c.id}`), needs = sc.items.find((it) => it.id === `disc-needs-${c.id}`);
      assert.ok(name.size >= 13, "larger than a flat disc's 11 px");
      const bottom = (needs ?? name).y + (needs ?? name).h;
      assert.ok(bottom <= p.y - r - S.GLOBE_TITLE.gap + 1e-6, `${c.id}: clear above the globe`);
      const w = name.text.length * name.size * 0.6, box = { x: p.x - w / 2, y: name.y, w, h: bottom - name.y };
      for (const n of global.nodes.filter((x) => x.kind === "role" && x.shoal === c.id)) {
        const s = sc.nodeScreen.get(n.id);
        const nx = Math.max(box.x, Math.min(s.x, box.x + box.w)), ny = Math.max(box.y, Math.min(s.y, box.y + box.h));
        assert.ok(Math.hypot(s.x - nx, s.y - ny) > s.r, `${n.label}: not under ${c.id}'s name`);
      }
    }
  }
  // the flat view keeps its small titles
  const flat = S.buildScene(global, L.layoutGraph(global), { width: 1000, height: 700, tf: G.identity(), motion: "off" });
  assert.ok(flat.items.filter((it) => it.id.startsWith("disc-label-")).every((it) => it.size === 11));
});

test("2026-11-11: idle globes are fainter than in #153; a hovered one steps up as before", () => {
  assert.ok(SP.GLASS.idle.body < 0.07 && SP.GLASS.idle.lit < 0.34, "fainter idle than the 7 and 34 percent of #153");
  assert.deepEqual(SP.GLASS.focus, { body: 0.16, lit: 0.56 }, "the hovered step is kept");
  const total = (focused) => { const s = SP.sphereShade("t", 0, 0, 1, "#50d090", 1, focused); return opacityOf([s.body, ...s.paths.map((p) => p.bg.color)]); };
  assert.ok(total(true) - total(false) >= 0.25, "hovering clearly lifts it");
});

test("2026-11-11: the bowl from above: no near wall in the way, you at the middle drawn larger, nearest", () => {
  const la = L.layoutGraph(alpha);
  for (const cam of [D.camera("tilt"), D.camera("iso"), D.camera("iso", Math.PI / 3)]) {
    const pa = D.projectLayout(alpha, la, cam), fr = pa.bowl.frame;
    // the cut is past where the camera sees over the near wall (a point of the unit sphere faces it when u.z > 1 / d),
    // by enough that the outer wall shows beside the opening (2026-11-13: 26 degrees of it, 17 before): most of the
    // inside is seen through the opening, and what is not is the near wall, on the camera's side of the axis, clear of
    // the bottom, under the shell
    const toward = { x: -fr.pole.z * fr.pole.x, y: -fr.pole.z * fr.pole.y, z: 1 - fr.pole.z * fr.pole.z };
    let seen = 0, all = 0;
    for (let i = 1; i <= 24; i++) for (let j = 0; j < 48; j++) {
      const phi = (2 * Math.PI * j) / 48, u = SP.bowlPoint(fr, SP.rimTheta(fr, phi) * (i / 24), phi);
      all++;
      assert.ok(SP.bowlKept(fr, u));
      if (SP.bowlSeen(fr, u) <= 1 + 1e-9) seen++;
      else assert.ok(i >= 4 && u.x * toward.x + u.y * toward.y + u.z * toward.z > 0, "only the near wall, on the camera's side, is hidden");
    }
    assert.ok(seen / all >= 0.7, `the inner surface is seen: ${seen}/${all}`);
    const user = alpha.nodes.find((n) => n.kind === "user"), roles = alpha.nodes.filter((n) => n.kind === "role");
    assert.ok(pa.scaleOf.get(user.id) >= 1.2, "you read larger than in #153 (1)");
    for (const n of roles) assert.ok(pa.scaleOf.get(user.id) >= 1.12 * pa.scaleOf.get(n.id), `you, nearer, larger than ${n.label}`);
    assert.equal(pa.order.findIndex((n) => n.id === user.id) > Math.max(...roles.map((n) => pa.order.indexOf(n))), true, "drawn after every role");
    // seen from above and from the side: the bottom lands below and beside you, the rim is a turned ellipse, the far
    // wall rises a little past a hemisphere's rim (2026-11-13: more of the back shows) and only the near wall is cut lower
    const pole = SP.bowlProject(fr, fr.pole);
    // the opening view (2026-11-13, the maintainer's) is turned far round to the side and tipped a little below level, so
    // the bottom lands well to the right, a little above the middle, and you out to the left of it, over the opening
    const yp = SP.bowlProject(fr, pa.bowl.you);
    assert.ok(pole.x > 0.6 && pole.y < 0 && pole.y > -0.4, `the pole off the middle, to the side: ${pole.x.toFixed(2)}, ${pole.y.toFixed(2)}`);
    assert.ok(pole.x - yp.x > 0.8, `you well left of the bottom: ${(pole.x - yp.x).toFixed(2)}`);
    assert.ok(Math.abs(fr.rim.m[1]) > 0.05 * Math.max(fr.rim.m[0], fr.rim.m[2]), "the rim's ellipse is turned, not square to the screen");
    const rims = Array.from({ length: 72 }, (_, j) => SP.rimTheta(fr, (2 * Math.PI * j) / 72));
    const far = Math.PI / 2 + SP.BOWL_FAR_EXTRA;
    assert.ok(SP.BOWL_FAR_EXTRA >= (8 * Math.PI) / 180 && Math.max(...rims) <= far + 1e-9 && Math.max(...rims) > far - 0.01 && Math.min(...rims) < Math.PI / 2 - 0.1, "far rim past the equator, near rim lower");
    assert.ok(Math.min(...rims) > Math.PI / 4 + 0.05 && SP.bowlRings(fr).length >= 3, "three circles of latitude are whole (seen from the side, the near rim is low)");
    // 2026-11-13: your shadow falls from the bowl's one light (the light of the inside's shading and the edges' shadows),
    // where its ray through you meets the wall behind you: below you and clear of you at the opening views, so it reads
    // as yours, floating in front; dark enough to be seen, about your size or larger (a point light's shadow spreads)
    const sc = S.buildScene(alpha, pa, { width: 1000, height: 700, tf: G.identity(), motion: "off" });
    const shadow = sc.items.filter((it) => it.id.startsWith("bowl-shadow-"));
    const Rs = pa.bowl.R, you = pa.pos.get(user.id), youR = sc.nodeScreen.get(user.id).r / Rs;
    // (drawn at the bowl's size: how many layers it takes goes by its size on screen)
    const layers = SP.bowlShadow(fr, 0, 0, Rs, youR, pa.bowl.you).map((l) => ({ ...l, x: l.x / Rs, y: l.y / Rs, a: { x: l.a.x / Rs, y: l.a.y / Rs } })), sh = layers.at(-1);
    assert.ok(shadow.length === layers.length && shadow.every((it) => it.cmds.length === 4), "drawn, layer for layer, in two arcs each");
    const c = SP.bowlProject(fr, SP.bowlCast(fr, pa.bowl.you));
    assert.ok(Math.hypot(sh.x - c.x, sh.y - c.y) < 0.02 * youR, "its middle where the ray meets the wall");
    const off = { x: sh.x - you.x / Rs, y: sh.y - you.y / Rs }, apart = Math.hypot(off.x, off.y) / youR;
    assert.ok(SP.rimNorm(fr, sh) < 1 && SP.bowlShadowSeen(fr, pa.bowl.you), "on the inside, seen through the opening");
    // (6 radii at your old size, 22; you are 18 since 2026-11-15, the same distance is 22/18 as many radii)
    assert.ok(off.y > 0 && apart > 1 && apart < 6 * 22 / 18, `below you and clear of you: ${apart.toFixed(2)} of your radius`);
    assert.ok(1 - layers.reduce((w, l) => w * (1 - l.alpha), 1) > 0.4, "dark enough to be seen");
    assert.ok(Math.hypot(layers[0].a.x, layers[0].a.y) > 0.8 * youR && layers.length >= 8, "about your size, soft at its edge");
    // the washes are strong enough that two hosts read apart, light enough that edges and arrows over them read
    assert.ok(SP.BOWL.wash >= 0.12 && SP.BOWL.wash <= 0.22);
  }
});

test("2026-11-13: the bowl's inside is smooth: fine glow layers and fine depth caps, no step and no topographic ring shows", () => {
  for (const alphaT of [0.4, 0.6]) {
    const fr = SP.bowlFrame(alphaT), layers = SP.bowlGlow(fr, 0, 0, 1);
    // 2026-11-12: 16 layers at 2 of 255 each (not 20 at 5), and a linear sweep toward the lit spot (no steps) for the rest
    // of the light the 44 layers gave, so the bowl costs 168 fewer path commands for the same look
    assert.ok(layers.length >= 16 && layers.length <= 20 && SP.BOWL.glow * 255 <= 2.01, "16 or more layers at 2 of 255 each");
    const total = 1 - (1 - Math.round(SP.BOWL.glow * 255) / 255) ** layers.length;
    const spotAt = layers.at(-1), sweep = SP.BOWL.sweep * SP.bowlSweep(fr).at(spotAt.x, spotAt.y);
    const atSpot = 1 - (1 - total) * (1 - sweep);
    // 2026-11-13: more light at the lit spot than the 0.25 to 0.34 before (the sweep carries it, with no steps), for depth
    assert.ok(atSpot > 0.3 && atSpot < 0.6, `the light at the lit spot: ${atSpot.toFixed(3)}`);
    // the lit spot is where the bowl's light falls brightest on the inside seen through the opening
    const spot = SP.bowlSpot(fr), best = SP.bowlLitAt(fr, spot.u);
    for (let i = 0; i <= 12; i++) for (let j = 0; j < 24; j++) {
      const phi = (2 * Math.PI * j) / 24, u = SP.bowlPoint(fr, (SP.rimTheta(fr, phi) * i) / 12, phi);
      if (SP.bowlSeen(fr, u) <= 0.85) assert.ok(SP.bowlLitAt(fr, u) <= best + 0.02, "no brighter point seen");
    }
    assert.ok(SP.bowlSweep(fr).at(2 * fr.rim.cx - spotAt.x, 2 * fr.rim.cy - spotAt.y) < SP.bowlSweep(fr).at(spotAt.x, spotAt.y) - 0.25, "and less across from it");
    // each layer inside the one before it, and all inside the rim
    const pts = (e) => Array.from({ length: 24 }, (_, i) => { const t = (2 * Math.PI * i) / 24; return { x: e.x + e.a.x * Math.cos(t) + e.b.x * Math.sin(t), y: e.y + e.a.y * Math.cos(t) + e.b.y * Math.sin(t) }; });
    for (const p of pts(layers[0])) assert.ok(Math.abs(SP.rimNorm(fr, p) - 1) < 1e-9, "the outermost layer is the rim");
    for (let i = 1; i < layers.length; i++) {
      const prev = layers[i - 1], m = fr.rim.m;
      for (const p of pts(layers[i])) {
        const x = p.x - prev.x, y = p.y - prev.y;
        assert.ok(m[0] * x * x + 2 * m[1] * x * y + m[2] * y * y <= prev.s * prev.s + 1e-9, "nested");
      }
    }
    // the depth: many caps round the bottom, nested, each a few of 255, all whole below the rim (2026-11-13: four caps
    // of 14 of 255 read as topographic rings)
    const caps = SP.bowlCaps(fr), low = Math.min(...Array.from({ length: 72 }, (_, j) => SP.rimTheta(fr, (2 * Math.PI * j) / 72)));
    assert.ok(caps.length === SP.BOWL_DEPTH && SP.BOWL_DEPTH >= 12 && SP.BOWL.deep * 255 <= 8.01, `${caps.length} caps at ${(SP.BOWL.deep * 255).toFixed(1)} of 255`);
    assert.ok(caps.every((t, i) => t < low && (i === 0 || t < caps[i - 1])), "nested, whole");
    assert.equal(SP.bowlDepthAt(fr, fr.pole), SP.BOWL_DEPTH, "the bottom under every cap");
    assert.equal(SP.bowlDepthAt(fr, SP.bowlPoint(fr, low - 0.01, 0.5)), 0, "the wall by the rim under none");
    // across the inside, along lines every way, the color steps by at most three of 255 between neighboring points
    // (under as many of the lip's shade's layers: their own steps are held to the same in the soft-shade test below):
    // no cap's edge shows; and the bottom is darker
    const rgb = (h) => [1, 3, 5].map((i) => parseInt(h.slice(i, i + 2), 16));
    let worst = 0, lit = 0;
    for (const ang of [0, 0.7, 1.4, 2.1, 2.8]) {
      let prev = null;
      for (let i = -150; i <= 150; i++) {
        const p = { x: fr.rim.cx + (i / 150) * fr.rim.w * Math.cos(ang), y: fr.rim.cy + (i / 150) * fr.rim.h * Math.sin(ang) };
        if (SP.rimNorm(fr, p) > 0.995) { prev = null; continue; }
        const u = SP.bowlSurfaceAt(fr, p.x, p.y), key = SP.rimShadeAt(fr, u).length;
        const c = rgb(SP.bowlColorAt(fr, p.x, p.y, null));
        if (prev && prev.key === key) worst = Math.max(worst, ...c.map((v, k) => Math.abs(v - prev.c[k])));
        lit = Math.max(lit, c[0]);
        prev = { c, key };
      }
    }
    assert.ok(worst <= 3 && lit > 80, `smooth (worst step ${worst}) and lit (${lit})`);
  }
  const sc = S.buildScene(alpha, D.projectLayout(alpha, L.layoutGraph(alpha), D.camera("iso")), { width: 1000, height: 700, tf: G.identity(), motion: "off" });
  const glow = sc.items.filter((it) => it.id.startsWith("bowl-glow-"));
  assert.equal(glow.length, SP.BOWL_GLOW);
  assert.ok(glow.every((it) => it.cmds.length === 6 && it.bg.color.endsWith("02")), "a conjugate ellipse each, 2 of 255");
  const deep = sc.items.filter((it) => it.id.startsWith("bowl-deep-"));
  assert.ok(deep.length === SP.BOWL_DEPTH && deep.every((it) => it.fill && it.cmds.length === 6 && alphaOf(it.bg.color) <= 8 / 255 + 1e-9), "a fine cap each, a few of 255");
  // the rings of latitude are faint guides, strokes, not steps in the shading
  const rings = sc.items.find((it) => it.id === "bowl-rings");
  assert.ok(!rings.fill && alphaOf(rings.bg.color) <= 0.12 && rings.width <= 0.9, "faint guide rings");
});

test("2026-11-12: the bowl reads as a bowl: a lip round the opening, the near wall's outside, depth to the bottom", () => {
  for (const cam of [D.camera("tilt"), D.camera("iso"), D.camera("iso", Math.PI / 3)]) {
    const pa = D.projectLayout(alpha, L.layoutGraph(alpha), cam), fr = pa.bowl.frame;
    const ell = (e, t) => ({ x: e.cx + e.a.x * Math.cos(t) + e.b.x * Math.sin(t), y: e.cy + e.a.y * Math.cos(t) + e.b.y * Math.sin(t) });
    // the lip: its outer edge outside the rim all round, a band a few hundredths of a radius wide
    for (let j = 0; j < 36; j++) {
      const q = ell(fr.lip, (2 * Math.PI * j) / 36), r = SP.rimNorm(fr, q);
      assert.ok(r > 1.01 && r < 1.12, `the lip's outer edge outside the rim: ${r.toFixed(3)}`);
    }
    const lip = SP.lipCmds(fr, 0, 0, 1);
    assert.ok(lip[0][0] === "M" && lip.at(-1)[0] === "Z" && lip.filter((c) => c[0] === "C").length === 8, "one closed band: out round, back round");
    // the near wall's outside: a thin crescent below the lip on the near side (the bottom's side), outside it
    const shell = SP.crescentCmds(fr, 0, 0, 1);
    assert.ok(shell.length > 3, "the near wall's outside shows");
    const pts = shell.flatMap((c) => (c[0] === "Z" ? [] : [{ x: c.at(-2), y: c.at(-1) }]));
    const pole = SP.bowlProject(fr, fr.pole);
    for (const q of pts) assert.ok(SP.rimNorm(fr, q) > 1.01, "the crescent is outside the rim");
    const mid = pts.reduce((m, q) => ({ x: m.x + q.x / pts.length, y: m.y + q.y / pts.length }), { x: 0, y: 0 });
    assert.ok((mid.x - fr.rim.cx) * (pole.x - fr.rim.cx) + (mid.y - fr.rim.cy) * (pole.y - fr.rim.cy) > 0, "on the near side, where the bottom is");
    assert.ok(Math.max(...pts.map((q) => Math.hypot(q.x, q.y))) - Math.min(...pts.map((q) => SP.rimNorm(fr, q) > 1.01 ? Math.hypot(q.x, q.y) : 9)) < 0.12, "thin");
    // the lip's shade: under the rim on the light's side (upper left), and the lit spot (lower right) out of it
    const shade = SP.rimShade(fr, 0, 0, 1);
    assert.ok(shade, "the lip shades the inside");
    const a = { x: shade.cmds[0][1], y: shade.cmds[0][2] };
    assert.ok(Math.abs(SP.rimNorm(fr, a) - 1) < 1e-6, "it starts on the rim");
    // 2026-11-13: from the bowl's one light: dark just under the rim on the light's side, lit at the lit spot
    // (from where the light was placed, the bowl's old opening view, where it comes in at a slant; from the opening view
    // since 2026-11-13 it comes in nearly square through the opening and the shade is a sliver under the top of the rim)
    for (const f of [SP.bowlFrame(SP.BOWL_LIGHT.tilt, SP.BOWL_DIST, SP.BOWL_LIGHT.turn), fr]) {
      const sl = SP.bowlLightDir(f), rc = { x: f.rim.cx, y: f.rim.cy };
      let q = null;
      for (let j = 0; j < 360; j++) {
        const t = (2 * Math.PI * j) / 360, e = { x: rc.x + f.rim.a.x * Math.cos(t) + f.rim.b.x * Math.sin(t), y: rc.y + f.rim.a.y * Math.cos(t) + f.rim.b.y * Math.sin(t) };
        if (!q || (e.x - rc.x) * sl.x + (e.y - rc.y) * sl.y > (q.x - rc.x) * sl.x + (q.y - rc.y) * sl.y) q = e;
      }
      const dark = SP.bowlSurfaceAt(f, rc.x + 0.96 * (q.x - rc.x), rc.y + 0.96 * (q.y - rc.y)), lit = SP.bowlSpot(f).u;
      assert.ok(f === fr || (dark && SP.inRimShade(f, dark)), "dark under the lip on the light's side");
      assert.ok(!SP.inRimShade(f, lit) && SP.bowlLitAt(f, lit) > 0.25, "lit at the lit spot");
    }
    const sl = SP.bowlLightDir(fr);
    // the lip's shadow edge stays on the inside: where the light's ray past the rim meets the wall
    for (const c of shade.cmds) if (c[0] !== "Z") assert.ok(SP.rimNorm(fr, { x: c.at(-2), y: c.at(-1) }) <= 1 + 1e-6, "the shade inside the rim");
    assert.ok(sl.x * fr.cut.n.x + sl.y * fr.cut.n.y + sl.z * fr.cut.n.z > 0.5, "the light comes in through the opening");
    // depth: fine caps round the bottom (the smoothness test has them), and four faint guide rings, every one whole
    // (seen from the old opening view, where the light comes in at a slant; from the side, the opening view since
    // 2026-11-13, the near rim is lower, so the top ring is left out, and the light falls straight in onto the bottom)
    assert.equal(SP.BOWL_RINGS.length, 4);
    const fo = SP.bowlFrame(SP.BOWL_LIGHT.tilt, SP.BOWL_DIST, SP.BOWL_LIGHT.turn), lowest = (f) => Math.min(...Array.from({ length: 72 }, (_, j) => SP.rimTheta(f, (2 * Math.PI * j) / 72)));
    assert.ok(Math.max(...SP.BOWL_RINGS) < lowest(fo) && SP.bowlRings(fo).length === 4, "every ring whole, below the rim");
    assert.ok(SP.bowlRings(fr).length >= 3 && SP.bowlRings(fr).every((t) => t < lowest(fr)), "and from the side, every ring drawn whole");
    assert.equal(SP.bowlDepthAt(fr, fr.pole), SP.BOWL_DEPTH);
    const lum = (h) => [1, 3, 5].reduce((t, i) => t + parseInt(h.slice(i, i + 2), 16), 0);
    const ring = (t, phi) => SP.bowlProject(fo, SP.bowlPoint(fo, t, phi));
    for (const phi of [0, 2, 4]) {
      // (the wall above, where it is seen: on the near side the near wall hides the inside above 0.73 since 2026-11-13)
      const inner = ring(0.1, phi), outer = ring(Math.min(0.95, 0.9 * SP.seenTheta(fo, phi)), phi);
      assert.ok(lum(SP.bowlColorAt(fo, inner.x, inner.y, null)) < lum(SP.bowlColorAt(fo, outer.x, outer.y, null)) + 40, "the bottom no lighter than the wall above it");
    }
    const sc = S.buildScene(alpha, pa, { width: 1000, height: 700, tf: G.identity(), motion: "off" });
    assert.equal(sc.items.filter((it) => it.id.startsWith("bowl-deep-")).length, SP.BOWL_DEPTH);
    assert.equal(sc.items.find((it) => it.id === "bowl-rings").cmds.filter((c) => c[0] === "M").length, SP.bowlRings(fr).length);
  }
});

test("2026-11-11: the hosts' lunes tile the whole bowl, with no gaps", () => {
  const TAU = 2 * Math.PI;
  for (const H of [1, 2, 3, 5]) {
    // the flat view's sectors: spans by weight, with a gap between each
    const gap = H > 1 ? 0.26 : 0, w = Array.from({ length: H }, (_, i) => 1 + i), tw = w.reduce((t, x) => t + x, 0);
    let a0 = -Math.PI / 2 + gap / 2;
    const bands = w.map((x, i) => { const span = ((TAU - gap * H) * x) / tw, b = { host: `host-${i}`, a0, a1: a0 + span }; a0 += span + gap; return b; });
    for (const yaw of [0, 1.1]) {
      const lunes = D.bowlLunes(bands, yaw);
      assert.deepEqual(lunes.map((b) => b.host), bands.map((b) => b.host), "in the bands' order");
      assert.ok(Math.abs(lunes.reduce((t, b) => t + b.a1 - b.a0, 0) - TAU) < 1e-9, `${H} hosts: the spans add up to a whole turn`);
      const sorted = [...lunes].sort((a, b) => a.a0 - b.a0);
      for (let i = 1; i < H; i++) assert.ok(Math.abs(sorted[i].a0 - sorted[i - 1].a1) < 1e-9, "each lune meets the next");
      for (const b of lunes) assert.ok(b.a0 <= b.s0 + 1e-9 && b.s1 <= b.a1 + 1e-9, "a lune holds its host's sector");
    }
  }
  // the fixture: every point seen inside the rim is one host's or the other's
  for (const cam of [D.camera("tilt"), D.camera("iso", -Math.PI / 5)]) {
    const pa = D.projectLayout(alpha, L.layoutGraph(alpha), cam), fr = pa.bowl.frame;
    let inside = 0;
    const hosts = new Set();
    for (let i = -40; i <= 40; i++) for (let j = -40; j <= 40; j++) {
      const s = { x: fr.rim.cx + (i / 40) * fr.rim.w, y: fr.rim.cy + (j / 40) * fr.rim.h };
      if (SP.rimNorm(fr, s) > 0.999) continue;
      inside++;
      const b = S.bowlHostAt(fr, pa.bands, s.x, s.y);
      assert.ok(b, `a host at ${s.x.toFixed(2)}, ${s.y.toFixed(2)}`);
      hosts.add(b.host);
    }
    assert.ok(inside > 4000 && hosts.size === pa.bands.length, "the hosts share all of it");
  }
});

test("2026-11-12: the arrows orbit the camera, kept in range; the bowl never flips", () => {
  const DEG = Math.PI / 180;
  // no orbit: the presets as they were
  for (const name of ["tilt", "iso"]) {
    const c = D.camera(name), p = D.CAMERAS[name];
    assert.ok(c.pitch === p.pitch && c.yaw === p.yaw && c.spin === p.yaw && c.orbit.x === 0 && c.orbit.y === 0);
    assert.equal(D.bowlTurn(c), D.BOWL_HOME_TURN);
  }
  // the bowl opens turned far round to the side, at -14 degrees tilt and -70 turn (2026-11-13: the view the maintainer
  // orbited to from the old opening, 10 and -40, and picked); each axis reaches past it, down to -30 tilt and to 78 turn
  // either way, and the two together keep the axis at most 75 to 80 degrees off the line of sight, so the bowl never goes
  // edge-on; the opening view is inside every limit, with room to orbit on past it
  const near = (a, b) => Math.abs(a - b) < 1e-9;
  assert.ok(near(D.BOWL_HOME_TILT, -14 * DEG) && near(D.BOWL_HOME_TURN, -70 * DEG));
  assert.ok(D.BOWL_ALPHA_RANGE[0] <= D.BOWL_HOME_TILT - D.ORBIT_STEP && D.BOWL_ALPHA_RANGE[1] >= 60 * DEG, "further down and up");
  assert.ok(D.BOWL_BETA_RANGE[0] <= D.BOWL_HOME_TURN - 6 * DEG && D.BOWL_BETA_RANGE[1] >= 70 * DEG, "further left and right");
  assert.ok(D.BOWL_OFF_AXIS_MAX >= 75 * DEG && D.BOWL_OFF_AXIS_MAX <= 80 * DEG && Math.cos(D.BOWL_ALPHA_RANGE[1]) > Math.cos(D.BOWL_OFF_AXIS_MAX), "the tilt alone never reaches it");
  assert.ok(Math.cos(D.BOWL_HOME_TILT) * Math.cos(D.BOWL_HOME_TURN) > Math.cos(D.BOWL_OFF_AXIS_MAX - 6 * DEG), "the opening view well inside the combined limit");
  // the opening view (orbit 0) is where it was asked to be
  const a0 = D.bowlAngles({ x: 0, y: 0 });
  assert.ok(near(a0.alpha, D.BOWL_HOME_TILT) && near(a0.beta, D.BOWL_HOME_TURN), "not held back by any limit");
  const floor = Math.cos(D.BOWL_OFF_AXIS_MAX), offAxis = (o) => { const a = D.bowlAngles(o); return Math.cos(a.alpha) * Math.cos(a.beta); };
  assert.deepEqual(D.orbitBy("flat", { x: 1, y: 1 }, 0.1, 0.1, true), { x: 0, y: 0 }, "flat has no orbit");
  for (const name of ["tilt", "iso"]) {
    // per shoal: up tips the bowl further down the screen (looking down from higher), right turns it round to the right,
    // and each stops at its limit; a press past it goes to the limit and the rest is dropped, so the way back answers at
    // once, from a corner too
    const press = (o, dx, dy) => D.orbitBy(name, o, dx * D.ORBIT_STEP, dy * D.ORBIT_STEP, true);
    let o = { x: 0, y: 0 };
    const alpha0 = D.bowlTilt(D.camera(name));
    o = press(o, 0, 1);
    assert.ok(D.bowlTilt(D.camera(name, 0, o)) > alpha0, "up: tipped further");
    // from the opening view, turned far round, the combined limit stops the tilt short of its range: the rest of the
    // walk starts square on (turn 0), where each axis reaches its own limit first
    for (let i = 0; i < 20; i++) o = press(o, 0, 1);
    assert.ok(D.bowlTilt(D.camera(name, 0, o)) < D.BOWL_ALPHA_RANGE[1] && Math.abs(offAxis(o) - floor) < 1e-9, "up, turned far round: held at the combined limit");
    o = D.orbitBy(name, { x: -D.BOWL_HOME_TURN, y: 0 }, 0, 0, true);
    const seen = [];
    for (let i = 0; i < 20; i++) seen.push(o = press(o, 0, 1));
    assert.ok(near(D.bowlTilt(D.camera(name, 0, o)), D.BOWL_ALPHA_RANGE[1]), "held at the top limit");
    for (let i = 0; i < 30; i++) seen.push(o = press(o, 1, 0));
    const corner = o, turn = D.bowlTurn(D.camera(name, 0, o));
    assert.ok(Math.abs(offAxis(o) - floor) < 1e-9 && turn < D.BOWL_BETA_RANGE[1] - 0.2, `right, up high: held where the axis is ${(Math.acos(offAxis(o)) / DEG).toFixed(1)} degrees off`);
    const same = (a, b) => near(a.x, b.x) && near(a.y, b.y);
    assert.ok(same(press(corner, 1, 0), corner), "a press further right is dropped");
    assert.ok(same(press(corner, 0, 1), corner), "and further up");
    const left = press(corner, -1, 0), down = press(corner, 0, -1);
    assert.ok(near(D.bowlTurn(D.camera(name, 0, left)), turn - D.ORBIT_STEP) && near(left.y, corner.y), "one press back left moves a whole step");
    assert.ok(near(D.bowlTilt(D.camera(name, 0, down)), D.BOWL_ALPHA_RANGE[1] - D.ORBIT_STEP) && near(down.x, corner.x), "and one down");
    // low: the turn reaches further, up to its range or the combined limit
    for (let i = 0; i < 40; i++) seen.push(o = press(o, 0, -1));
    assert.ok(near(D.bowlTilt(D.camera(name, 0, o)), D.BOWL_ALPHA_RANGE[0]), "held at the bottom limit");
    for (let i = 0; i < 40; i++) seen.push(o = press(o, -1, 0));
    const lowLeft = D.bowlTurn(D.camera(name, 0, o));
    assert.ok(lowLeft < -70 * DEG && (near(lowLeft, D.BOWL_BETA_RANGE[0]) || Math.abs(offAxis(o) - floor) < 1e-9), `low, left as far as ${(lowLeft / DEG).toFixed(1)}`);
    assert.ok(near(D.bowlTurn(D.camera(name, 0, press(o, 1, 0))), lowLeft + D.ORBIT_STEP), "and back at once");
    for (const s of seen) assert.ok(offAxis(s) >= floor - 1e-9, "every press stays in view");
    // whatever the camera asks, the frame stays a bowl seen from in front: its bottom faces away, never more than the
    // limit off the line of sight
    for (const ask of [{ x: 9, y: 9 }, { x: -9, y: -9 }, { x: 9, y: -9 }, { x: -9, y: 9 }, { x: 2.1, y: 0.9 }]) {
      const c = D.camera(name, 0, ask), fr = SP.bowlFrame(D.bowlTilt(c), SP.BOWL_DIST, D.bowlTurn(c));
      assert.ok(fr.pole.z <= -floor + 1e-9, `the pole away from the camera: ${fr.pole.z.toFixed(2)}`);
      const held = D.orbitBy(name, ask, 0, 0, true);
      assert.ok(offAxis(held) >= floor - 1e-9 && near(offAxis(held), offAxis(ask)), "a stored orbit is held to what the camera shows");
    }
    // global: the pitch is held in its range, the yaw goes round freely, and `,` and `.` add to it as before; the
    // orbit is on top of the view's opening turn (GLOBAL_HOME)
    const home = D.GLOBAL_HOME[name] ?? { x: 0, y: 0 };
    let g = { x: 0, y: 0 };
    for (let i = 0; i < 20; i++) g = D.orbitBy(name, g, D.ORBIT_STEP, D.ORBIT_STEP, false);
    const gc = D.camera(name, 0.3, g, true);
    assert.ok(Math.abs(gc.pitch - D.PITCH_RANGE[1]) < 1e-12 && Math.abs(g.x) <= Math.PI + 1e-12);
    assert.ok(Math.abs(gc.yaw - (D.CAMERAS[name].yaw + 0.3 + home.x + g.x)) < 1e-12 && Math.abs(gc.spin - (D.CAMERAS[name].yaw + 0.3)) < 1e-12);
    for (let i = 0; i < 40; i++) g = D.orbitBy(name, g, 0, -D.ORBIT_STEP, false);
    assert.ok(Math.abs(D.camera(name, 0, g, true).pitch - D.PITCH_RANGE[0]) < 1e-12, "the planes never go edge-on");
  }
  // the global scene draws at any orbit
  const lay = L.layoutGraph(global);
  for (const o of [{ x: 0.5, y: 0.3 }, { x: -1, y: -0.5 }]) {
    const pl = D.projectLayout(global, lay, D.camera("iso", 0, o));
    assert.ok(finiteDeep([...pl.pos.values()]) && finiteDeep(S.buildScene(global, pl, { width: 1000, height: 700, tf: G.identity(), motion: "off" }).items));
  }
  assert.ok(D.ORBIT_STEP > 4 * DEG && D.ORBIT_STEP < D.YAW_STEP);
});

test("2026-11-12: you float in front of the inside: nearer than the surface behind you at every orbit", () => {
  const la = L.layoutGraph(alpha), user = alpha.nodes.find((n) => n.kind === "user"), roles = alpha.nodes.filter((n) => n.kind === "role");
  for (const name of ["tilt", "iso"]) for (const [ox, oy] of [[0, 0], [-24, 24], [24, -16], [40, 30], [-40, -30], [0, 30], [-30, -10], [90, 0], [90, 40],
    // 2026-11-12, the wider range: each limit, the corners and past them (held at the combined limit)
    [-40, 0], [120, 0], [0, 60], [0, -30], [120, 60], [-120, 60], [-120, -60], [120, -60], [60, 54], [-16, 54]]) {
    const DEG = Math.PI / 180, o = D.orbitBy(name, null, ox * DEG, oy * DEG, true), cam = D.camera(name, 0, o);
    const pa = D.projectLayout(alpha, la, cam), fr = pa.bowl.frame, Rs = pa.bowl.R, you = pa.bowl.you, at = `${name} ${ox},${oy}`;
    assert.ok(Math.abs(fr.alpha - D.bowlTilt(cam)) < 1e-12 && Math.abs(fr.beta - D.bowlTurn(cam)) < 1e-12, `${at}: the frame is the orbit's`);
    // you, up the axis toward the opening, are nearer the camera than the middle and than every role, drawn after them
    assert.ok(Math.abs(Math.hypot(you.x, you.y, you.z) - D.YOU_LIFT) < 1e-12 && you.z > 0.1, `${at}: toward the camera`);
    const yp = pa.pos.get(user.id);
    // and in front of the inner surface: the wall seen behind you (along the line of sight) is well behind you
    const wall = SP.bowlSurfaceAt(fr, yp.x / Rs, yp.y / Rs);
    assert.ok(wall && you.z - wall.z > 0.9, `${at}: the wall behind you is ${(you.z - (wall?.z ?? 0)).toFixed(2)} radii behind`);
    for (const n of roles) {
      const s = pa.surfaceOf.get(n.id), u = SP.bowlPoint(fr, s.theta, s.phi), p = pa.pos.get(n.id);
      assert.ok(u.z < you.z - 0.3, `${at}: ${n.label} behind you`);
      assert.ok(SP.bowlSeen(fr, u) <= 1.005 && SP.rimNorm(fr, { x: p.x / Rs, y: p.y / Rs }) <= D.BOWL_VIEW + 0.03 && SP.bowlKept(fr, u), `${at}: ${n.label} still seen through the rim`);
      assert.ok(pa.order.indexOf(n) < pa.order.indexOf(user) && pa.scaleOf.get(user.id) > pa.scaleOf.get(n.id) * 1.12, `${at}: you drawn over ${n.label}, larger`);
      // you never hide a role: it is clear of your disc on screen
      const gap = Math.hypot(p.x - yp.x, p.y - yp.y) - user.visual.r * pa.scaleOf.get(user.id) - n.visual.r * pa.scaleOf.get(n.id);
      assert.ok(gap > 0, `${at}: ${n.label} clear of you by ${gap.toFixed(1)}`);
    }
    // the scene: a plumb line from you down to the bottom, your shadow where the light's line through you meets the
    // wall, every ring of latitude drawn whole
    const sc = S.buildScene(alpha, pa, { width: 1000, height: 700, tf: G.identity(), motion: "off" });
    assert.ok(finiteDeep(sc.items), `${at}: no NaN`);
    const plumb = sc.items.find((it) => it.id === "bowl-plumb"), pole = SP.bowlProject(fr, fr.pole);
    assert.ok(plumb && Math.hypot(plumb.cmds[0][1] - yp.x, plumb.cmds[0][2] - yp.y) < 1e-6, `${at}: the plumb line starts at you`);
    assert.ok(Math.hypot(plumb.cmds[1][1] - Rs * pole.x, plumb.cmds[1][2] - Rs * pole.y) < 1e-6 && sc.items.some((it) => it.id === "bowl-foot"), `${at}: and stands at the bottom`);
    const sh = SP.bowlShadowAt(fr, you), shadow = sc.items.filter((it) => it.id.startsWith("bowl-shadow-"));
    // on the wall, on the ray from the bowl's light through you, past you (2026-11-13: one light for every shadow)
    const Lp = SP.bowlLightAt(fr), u = { x: you.x - Lp.x, y: you.y - Lp.y, z: you.z - Lp.z }, w = { x: sh.x - Lp.x, y: sh.y - Lp.y, z: sh.z - Lp.z };
    const cr = Math.hypot(u.y * w.z - u.z * w.y, u.z * w.x - u.x * w.z, u.x * w.y - u.y * w.x) / (Math.hypot(u.x, u.y, u.z) * Math.hypot(w.x, w.y, w.z));
    assert.ok(Math.abs(Math.hypot(sh.x, sh.y, sh.z) - 1) < 1e-9 && cr < 1e-9 && Math.hypot(w.x, w.y, w.z) > Math.hypot(u.x, u.y, u.z) + 0.3, `${at}: your shadow is the light's ray through you, on the wall past you`);
    if (SP.bowlShadowSeen(fr, you)) assert.ok(sh.z < you.z, `${at}: seen, it is behind you`);
    // drawn where it lands on the inside, seen through the opening (at the opening view and near it, always)
    const youR = sc.nodeScreen.get(user.id).r / Rs, want = SP.bowlShadow(fr, 0, 0, Rs, youR, you).length;
    assert.ok(shadow.length === (SP.bowlShadowSeen(fr, you) ? want : 0), `${at}: drawn where it is seen`);
    if (Math.abs(ox) <= 40 && Math.abs(oy) <= 30) assert.ok(shadow.length >= 8, `${at}: your shadow is seen, in fine steps`);
    const low = Math.min(...Array.from({ length: 72 }, (_, j) => SP.rimTheta(fr, (2 * Math.PI * j) / 72)));
    assert.ok(SP.bowlRings(fr).length >= 2 && SP.bowlRings(fr).every((t) => t < low), `${at}: the rings drawn are whole`);
    assert.equal(sc.items.find((it) => it.id === "bowl-rings").cmds.filter((c) => c[0] === "M").length, SP.bowlRings(fr).length);
    // (the bowl itself; your shadow on it is in the scene's budget)
    assert.ok(cmdCount(sc.items.filter((it) => it.t === "path" && it.id.startsWith("bowl-") && !it.id.startsWith("bowl-shadow-"))) <= 500, `${at}: the bowl's budget holds`);
  }
  // at the middle (no lift) the shadow is the point opposite its light
  // at the middle (no lift) the shadow is the far end of the light's ray through the middle
  const fr = D.projectLayout(alpha, la, D.camera("tilt")).bowl.frame, L0 = SP.bowlLightDir(fr), s0 = SP.bowlShadowAt(fr);
  assert.ok(Math.hypot(s0.x + L0.x, s0.y + L0.y, s0.z + L0.z) < 1e-12);
});

test("2026-11-12: in the bowl you are a small glass ball, finely graded, lit from the one light, cheap", () => {
  const user = alpha.nodes.find((n) => n.kind === "user");
  const pa = D.projectLayout(alpha, L.layoutGraph(alpha), D.camera("tilt"));
  const sc = S.buildScene(alpha, pa, { width: 1000, height: 700, tf: G.identity(), motion: "full" });
  const glass = sc.items.filter((it) => it.id.startsWith("you-glass-"));
  const at = sc.nodeScreen.get(user.id);
  assert.ok(glass.length > 0 && glass.every((it) => it.t === "path"), "you are drawn as paths");
  assert.ok(cmdCount(glass) === SP.YOU_GLASS_CMDS && SP.YOU_GLASS_CMDS <= 120, `well under 150 path commands: ${cmdCount(glass)}`);
  assert.ok(!sc.items.some((it) => it.id === `halo-in-${user.id}` || it.id === `body-${user.id}`), "no flat ring");
  // 2026-11-13: at full your halo still breathes, behind the glass (a native loop on a box: no path commands)
  const halo = sc.items.find((it) => it.id === `halo-${user.id}`);
  assert.ok(halo && halo.t === "box" && halo.loops?.some((l) => l.prop === "opacity") && sc.items.indexOf(halo) < sc.items.indexOf(glass[0]), "your halo breathes behind the glass");
  const still = S.buildScene(alpha, pa, { width: 1000, height: 700, tf: G.identity(), motion: "off" });
  assert.ok(!still.items.some((it) => it.id === `halo-${user.id}`), "and not at off");
  // the roundness: many faint layers, each inside the ball, none adding more than 2 percent (no band shows)
  const lit = glass.filter((it) => it.id.includes("-lit"));
  assert.ok(lit.length >= 10 && lit.every((it) => alphaOf(it.bg.color) <= 0.02), "fine steps");
  for (const it of glass.filter((x) => x.fill)) {
    const [, x0, y0] = it.cmds[0], [, rx, , , , , x1, y1] = it.cmds[1], cx = (x0 + x1) / 2, cy = (y0 + y1) / 2;
    assert.ok(Math.hypot(cx - at.x, cy - at.y) + rx <= at.r + 1e-6, `${it.id} inside the ball`);
  }
  // lit from the bowl's one light, as it is seen from you (2026-11-13): the highlight toward it, the body lighter there
  // and deep at the far limb (2026-11-18: colored glass, your color, not clear glass)
  const Ly = SP.bowlLightDir(pa.bowl.frame, pa.bowl.you), lc = SP.lightOf(Ly);
  assert.ok(Math.hypot(pa.bowl.youLight.x - Ly.x, pa.bowl.youLight.y - Ly.y, pa.bowl.youLight.z - Ly.z) < 1e-12, "the light from you");
  const spec = glass.filter((it) => it.id.includes("-spec")).at(-1), sx = (spec.cmds[0][1] + spec.cmds[1][6]) / 2, sy = spec.cmds[0][2];
  assert.ok(Math.hypot(sx - (at.x + 0.52 * at.r * lc.x), sy - (at.y + 0.52 * at.r * lc.y)) < 1e-6 && (sx - at.x) * lc.x + (sy - at.y) * lc.y > 0.1 * at.r * Math.hypot(lc.x, lc.y) && alphaOf(spec.bg.color) > 0.5, "a bright highlight toward the light");
  const body = glass[0];
  assert.ok(body.bg.kind === "linear" && alphaOf(body.bg.from) < alphaOf(body.bg.to) && alphaOf(body.bg.to) > 0.8, "lighter on the lit side, deep at the far limb");
  assert.ok(Math.cos(((body.bg.angle - 90) * Math.PI) / 180 - Math.atan2(-lc.y, -lc.x)) > 0.99, "graded along the light");
  // outside the bowl (flat, and the global view) you keep your ring and halo
  for (const [vm, lay] of [[alpha, L.layoutGraph(alpha)], [global, D.projectLayout(global, L.layoutGraph(global), D.camera("tilt"))]]) {
    const other = S.buildScene(vm, lay, { width: 1000, height: 700, tf: G.identity(), motion: "full" });
    assert.ok(!other.items.some((it) => it.id.startsWith("you-glass-")) && other.items.some((it) => it.id === `body-${user.id}`));
  }
});

test("2026-11-12: an edge from you tapers into the bowl: wide and bright at you, thin and dim at the wall, a small head there", () => {
  const user = alpha.nodes.find((n) => n.kind === "user"), DEG = Math.PI / 180;
  const mine = alpha.edges.filter((e) => e.src === user.id || e.dst === user.id);
  assert.ok(mine.length >= 2, "the fixture has edges at you");
  for (const [ox, oy] of [[0, 0], [-40, -30], [120, 60]]) {
    const pa = D.projectLayout(alpha, L.layoutGraph(alpha), D.camera("tilt", 0, D.orbitBy("tilt", null, ox * DEG, oy * DEG, true)));
    const sc = S.buildScene(alpha, pa, { width: 1000, height: 700, tf: G.identity(), motion: "off" });
    const you = sc.nodeScreen.get(user.id);
    for (const e of mine.filter((x) => !M.EDGE_DASH[x.cls])) {
      const core = sc.items.find((it) => it.id === `et-${e.id}`), casing = sc.items.find((it) => it.id === `etk-${e.id}`);
      assert.ok(core && casing && core.fill && cmdCount([core]) === 5, `${e.id}: a filled ribbon, five commands`);
      // the ribbon's width at each end, and which end is at you
      const c = core.cmds, w0 = Math.hypot(c[0][1] - c[3][5], c[0][2] - c[3][6]), w1 = Math.hypot(c[1][5] - c[2][1], c[1][6] - c[2][2]);
      const startAtYou = Math.hypot(c[0][1] - you.x, c[0][2] - you.y) < Math.hypot(c[1][5] - you.x, c[1][6] - you.y);
      assert.equal(startAtYou, e.src === user.id, `${e.id}: it starts at its source`);
      const [near, far] = startAtYou ? [w0, w1] : [w1, w0], [aNear, aFar] = startAtYou ? [core.bg.from, core.bg.to] : [core.bg.to, core.bg.from];
      assert.ok(near > 2 * far && far > 0.3, `${e.id}: ${near.toFixed(2)} wide at you, ${far.toFixed(2)} at the wall`);
      assert.ok(core.bg.kind === "linear" && alphaOf(aNear) > 1.4 * alphaOf(aFar), `${e.id}: brighter at you`);
      const p0 = startAtYou ? [c[0][1], c[0][2]] : [c[1][5], c[1][6]];
      assert.ok(!sc.items.some((it) => it.id.startsWith("ec-") && it.cmds.some((k) => k[0] === "M" && Math.hypot(k[1] - p0[0], k[2] - p0[1]) < 3)), `${e.id}: not also drawn as a plain line`);
    }
    // a head on the far wall is smaller than one at you, in step with how near each is (smaller than the square root gave)
    const sRole = Math.min(...alpha.nodes.filter((n) => n.kind === "role").map((n) => pa.scaleOf.get(n.id))), sYou = pa.scaleOf.get(user.id);
    // (0.8: orbited up over the opening, every role sits low on the wall, none far up the back)
    assert.ok(S.headScaleOf(sRole) < 0.8 && S.headScaleOf(sRole) < Math.sqrt(sRole / 1.25) - 0.05 && S.headScaleOf(sYou) > 1.2, `heads ${S.headScaleOf(sRole).toFixed(2)} on the wall, ${S.headScaleOf(sYou).toFixed(2)} at you`);
  }
  // the taper itself: from near to far, narrower and dimmer
  const t = S.taperOf(1.9, 0.8);
  assert.ok(t.w0 > 2 * t.w1 && t.a0 > t.a1, "narrower and dimmer away from you");
  // outside the bowl edges are as they were: no ribbons
  const g = S.buildScene(global, D.projectLayout(global, L.layoutGraph(global), D.camera("tilt")), { width: 1000, height: 700, tf: G.identity(), motion: "off" });
  assert.ok(!g.items.some((it) => it.id.startsWith("et-") || it.id.startsWith("etk-")));
});

test("2026-11-13: the bowl's one light: fixed to the bowl, and your shadow, an edge's and the lip's all fall from it, the same way", () => {
  const DEG = Math.PI / 180, la = L.layoutGraph(alpha), user = alpha.nodes.find((n) => n.kind === "user");
  // placed from the old opening view (10 tilt, -40 turn), and left there in the bowl's world when the opening view moved
  // round to the side (2026-11-13), so the new one is lit as the maintainer saw it when they picked it
  assert.ok(Math.abs(SP.BOWL_LIGHT.tilt - 10 * DEG) < 1e-12 && Math.abs(SP.BOWL_LIGHT.turn + 40 * DEG) < 1e-12, "placed from the old opening view");
  const placed = SP.bowlLightDir(SP.bowlFrame(SP.BOWL_LIGHT.tilt, SP.BOWL_DIST, SP.BOWL_LIGHT.turn));
  assert.ok(Math.hypot(placed.x - SP.BOWL_LIGHT.home.x, placed.y - SP.BOWL_LIGHT.home.y, placed.z - SP.BOWL_LIGHT.home.z) < 1e-9, "there: up and in front");
  const dot = (a, b) => a.x * b.x + a.y * b.y + a.z * b.z, sub = (a, b) => ({ x: a.x - b.x, y: a.y - b.y, z: a.z - b.z });
  const onRay = (Lp, q, w) => {
    const u = sub(q, Lp), v = sub(w, Lp), cr = { x: u.y * v.z - u.z * v.y, y: u.z * v.x - u.x * v.z, z: u.x * v.y - u.y * v.x };
    return Math.hypot(cr.x, cr.y, cr.z) / (Math.hypot(u.x, u.y, u.z) * Math.hypot(v.x, v.y, v.z)) < 1e-9 && dot(u, v) > dot(u, u);
  };
  let frame0 = null;
  for (const [ox, oy] of [[0, 0], [-24, -8], [24, -16], [-40, -30], [0, 30]]) {
    const pa = D.projectLayout(alpha, la, D.camera("tilt", 0, D.orbitBy("tilt", null, ox * DEG, oy * DEG, true))), fr = pa.bowl.frame, Rs = pa.bowl.R, at = `${ox},${oy}`;
    const Lp = SP.bowlLightAt(fr);
    // the light stays put on the bowl: the same in its own frame (bottom, e1, e2) at every orbit, above the opening
    const inFrame = [dot(Lp, fr.pole), dot(Lp, fr.e1), dot(Lp, fr.e2)];
    if (!frame0) frame0 = inFrame;
    assert.ok(inFrame.every((v, i) => Math.abs(v - frame0[i]) < 1e-9), `${at}: fixed to the bowl`);
    assert.ok(inFrame[0] < -2 && Math.abs(Math.hypot(Lp.x, Lp.y, Lp.z) - SP.BOWL_LIGHT.dist) < 1e-9, `${at}: above the opening, ${SP.BOWL_LIGHT.dist} radii out`);
    if (!ox && !oy) {
      const h = SP.bowlLightDir(fr);
      assert.ok(h.x < -0.3 && h.z > 0.6, "at the opening view: to the left, in front, shining in through the opening");
    }
    // your shadow, and each role's (an edge's end, just off the wall): on the sphere, where the ray from the light through
    // the caster leaves it
    const you = pa.bowl.you, ys = SP.bowlCast(fr, you);
    assert.ok(Math.abs(Math.hypot(ys.x, ys.y, ys.z) - 1) < 1e-9 && onRay(Lp, you, ys), `${at}: your shadow on the ray through you`);
    const ysp = SP.bowlProject(fr, ys), sy = pa.shadowOf.get(user.id);
    assert.ok(sy && Math.hypot(sy.x - Rs * ysp.x, sy.y - Rs * ysp.y) < 1e-6, `${at}: your edges' shadows start at your shadow`);
    const ways = [Math.atan2(sy.dy, sy.dx)];
    for (const n of alpha.nodes.filter((x) => x.kind === "role")) {
      // a role is a ball sitting on the wall at its place: its one point in the world is its middle, its radius (as
      // drawn at zoom 1) in from the surface along the radius (2026-11-13: before, its edges' ends were lifted to a
      // point its own cast was not made from)
      const s = pa.surfaceOf.get(n.id), u = SP.bowlPoint(fr, s.theta, s.phi), q = pa.world.get(n.id), rec = pa.casts.find((c) => c.id === `r-${n.id}`);
      const rw = rec.r0 / Rs, want = { x: (1 - rw) * u.x, y: (1 - rw) * u.y, z: (1 - rw) * u.z };
      assert.ok(Math.hypot(q.x - want.x, q.y - want.y, q.z - want.z) < 1e-9 && rw > SP.BOWL_LIFT_CLEAR && rw < 0.12, `${at}: ${n.label}: a ball of ${rw.toFixed(3)} radii on the wall`);
      const w = SP.bowlCast(fr, q), sh = pa.shadowOf.get(n.id);
      assert.ok(onRay(Lp, q, w), `${at}: ${n.label}: on the ray`);
      if (!sh) continue;
      const wp = SP.bowlProject(fr, w);
      assert.ok(Math.hypot(sh.x - Rs * wp.x, sh.y - Rs * wp.y) < 1e-6, `${at}: ${n.label}: its edges' shadows end there`);
      ways.push(Math.atan2(sh.dy, sh.dx));
    }
    // on screen they all point the same way from their casters, near enough (the wall curves, and the light is near)
    for (const w of ways) assert.ok(Math.cos(w - ways[0]) > 0.5, `${at}: the same way as yours (${(w - ways[0]).toFixed(2)} rad)`);
    // the lip's shade: its shadow edge is the light's ray past each rim point, meeting the wall again
    const shade = SP.rimShade(fr, 0, 0, 1);
    if (shade) for (const c of shade.cmds) if (c[0] !== "Z") assert.ok(SP.rimNorm(fr, { x: c.at(-2), y: c.at(-1) }) <= 1 + 1e-6, `${at}: the lip's shade inside the rim`);
    // the bowl's shadow on its floor: the ray through its middle meets the floor, below the bowl
    const st = pa.stems[0];
    if (st.shadow) assert.ok(onRay(Lp, { x: 0, y: 0, z: 0 }, st.shadow.at) && Math.abs(dot(st.shadow.at, fr.pole) - SP.BOWL_FLOOR) < 1e-9, `${at}: the bowl's floor shadow`);
    // 2026-11-14: the scene draws no edge's or role's shadow on the inside; your shadow stays
    const sc = S.buildScene(alpha, pa, { width: 1000, height: 700, tf: G.identity(), motion: "off" });
    assert.ok(!sc.items.some((it) => it.id.startsWith("edge-shadow") || it.id.startsWith("shadow-r-")) && !sc.edgeShadows.length, `${at}: no edge or role shadows`);
  }
});

// sRGB hex to CIE Lab (D65), and the CIE76 distance between two colors
const labOf = (hex) => {
  const lin = (c) => (c <= 0.04045 ? c / 12.92 : ((c + 0.055) / 1.055) ** 2.4);
  const [r, g, b] = [1, 3, 5].map((i) => lin(parseInt(hex.slice(i, i + 2), 16) / 255));
  const X = (0.4124 * r + 0.3576 * g + 0.1805 * b) / 0.95047, Y = 0.2126 * r + 0.7152 * g + 0.0722 * b, Z = (0.0193 * r + 0.1192 * g + 0.9505 * b) / 1.08883;
  const f = (t) => (t > 216 / 24389 ? Math.cbrt(t) : (24389 / 27 * t + 16) / 116);
  return [116 * f(Y) - 16, 500 * (f(X) - f(Y)), 200 * (f(Y) - f(Z))];
};
const deltaE = (a, b) => { const p = labOf(a), q = labOf(b); return Math.hypot(p[0] - q[0], p[1] - q[1], p[2] - q[2]); };

test("2026-11-13: host colors are clearly distinct, readable on the canvas, and their lunes read apart in the bowl", () => {
  const H = M.HOST_COLORS;
  assert.ok(H.length >= 6 && new Set(H).size === H.length);
  for (let i = 0; i < H.length; i++) for (let j = i + 1; j < H.length; j++) assert.ok(deltaE(H[i], H[j]) >= 30, `${H[i]} and ${H[j]}: ${deltaE(H[i], H[j]).toFixed(1)} apart`);
  // most groups run on one or two hosts: the first two are far apart (the old first two were 45)
  assert.ok(deltaE(H[0], H[1]) >= 70, `the first two: ${deltaE(H[0], H[1]).toFixed(1)} apart`);
  for (const c of H) assert.ok(G.contrast(c, M.PALETTE.panelSolid) >= 4.5 && G.contrast(c, S.DEPTH_BG.to) >= 3, `${c}: a label in it reads on the rail and the canvas`);
  // in the bowl, the same point washed in each of the two hosts' colors reads apart (the old wash: about 3.5)
  for (const cam of [D.camera("tilt"), D.camera("tilt", 0, D.orbitBy("tilt", null, 0.4, 0.3, true))]) {
    const pa = D.projectLayout(alpha, L.layoutGraph(alpha), cam), fr = pa.bowl.frame;
    assert.equal(pa.bands.length, 2);
    for (const p of [{ x: fr.rim.cx, y: fr.rim.cy }, SP.bowlSpot(fr), SP.bowlProject(fr, SP.bowlPoint(fr, 0.15, 0))]) {
      const [a, b] = pa.bands.map((x) => SP.bowlColorAt(fr, p.x, p.y, x.color));
      assert.ok(deltaE(a, b) >= 9, `the two hosts' lunes at ${p.x.toFixed(2)}, ${p.y.toFixed(2)}: ${deltaE(a, b).toFixed(1)} apart`);
    }
    const sc = S.buildScene(alpha, pa, { width: 1000, height: 700, tf: G.identity(), motion: "off" });
    for (const b of pa.bands) assert.ok(alphaOf(sc.items.find((it) => it.id === `bowl-host-rim-${b.host}`).bg.color) >= 0.6, "a host's outline in its color");
  }
});

test("2026-11-13: depth edges stand out from the bowl and the canvas: a lighter core over a dark casing", () => {
  for (const tier of ["hot", "warm", "cold", "struct", "stale"]) {
    const bk = { tier, ...M.TIER_STYLE[tier], color: M.EDGE_COLOR.msg }, k = S.edgeCasing(bk);
    assert.ok(k.alpha >= 0.4 && k.width >= bk.core + 2.5, `${tier}: a dark casing`);
    assert.ok(k.coreAlpha >= Math.min(1, bk.coreAlpha + 0.1) - 1e-9, `${tier}: a stronger core`);
    assert.ok(G.contrast(k.color, "#04050a") > G.contrast(bk.color, "#04050a"), `${tier}: a lighter ink`);
  }
  const pa = D.projectLayout(alpha, L.layoutGraph(alpha), D.camera("tilt")), fr = pa.bowl.frame;
  const sc = S.buildScene(alpha, pa, { width: 1000, height: 700, tf: G.identity(), motion: "off" });
  // over the brightest and the darkest of the inside, the core reads against its casing
  for (const p of [SP.bowlSpot(fr), SP.bowlProject(fr, fr.pole)]) {
    const under = SP.bowlColorAt(fr, p.x * 0.99, p.y * 0.99, null);
    for (const it of sc.items.filter((x) => x.id.startsWith("ec-") && !x.id.includes("fade"))) {
      const core = G.mix(under, it.bg.color.slice(0, 7), alphaOf(it.bg.color));
      const casing = sc.items.find((x) => x.id === `ek-${it.id.slice(3)}`), dark = G.mix(under, casing.bg.color.slice(0, 7), alphaOf(casing.bg.color));
      assert.ok(G.contrast(core, dark) >= 1.8, `${it.id}: ${G.contrast(core, dark).toFixed(2)} against its casing`);
    }
  }
});

test("2026-11-13: every role that needs you or asks you pulses at full and balanced, in every view; none at low or off", () => {
  const d = structuredClone(doc), byId = new Map(d.nodes.map((n) => [n.id, n]));
  const set = (id, state, work = null) => { const n = byId.get(`${A}:${id}`); n.state = { ...n.state, ...state }; if (work) n.work = { ...n.work, ...work }; };
  // the live states: an ask, a prompt (an event, and a question in a self wait), auth, a design call, an empty queue
  // the row counts, sources, and a CI wait with an open ask (asked)
  set("core", { class: "wait", event: "user-ask", group: "human", needs_you: true, reasons: [] }, { asks: [{ id: "q1", text: "?" }] });
  set("dist-ci", { class: "wait", event: "local-ci", group: "system", needs_you: true, reasons: [] }, { asks: [{ id: "q2", text: "?" }] });
  set("addressing", { class: "wait", event: "self", group: "self", needs_you: true, reasons: ["blocked-on-question"] });
  set("bench", { class: "wait", event: "user-design", group: "human", needs_you: true, reasons: [] });
  set("scribe", { class: "wait", event: "assignment", group: "human", needs_you: true, since_s: 60, reasons: [] });
  set("registry", { class: "wait", event: "sources", group: "human", needs_you: true, reasons: [] });
  const keys = (vm) => new Set(vm.nodes.filter((n) => n.kind === "role" && n.visual.needsYou).map((n) => n.visual.key));
  const vmA = M.buildModel(d, A), vmG = M.buildModel(d, "global");
  for (const k of ["ask", "prompt", "auth", "design", "assign", "sources"]) assert.ok(keys(vmA).has(k), `the fixture has a ${k} role`);
  const DEG = Math.PI / 180;
  const views = [
    ["flat", vmA, L.layoutGraph(vmA)], ["bowl", vmA, D.projectLayout(vmA, L.layoutGraph(vmA), D.camera("tilt"))],
    ["bowl orbited", vmA, D.projectLayout(vmA, L.layoutGraph(vmA), D.camera("iso", 0, D.orbitBy("iso", null, -30 * DEG, 20 * DEG, true)))],
    ["global flat", vmG, L.layoutGraph(vmG)], ["global depth", vmG, D.projectLayout(vmG, L.layoutGraph(vmG), D.camera("tilt"))],
    ["global orbited", vmG, D.projectLayout(vmG, L.layoutGraph(vmG), D.camera("iso", 0.4, { x: 0.6, y: 0.2 }))],
  ];
  for (const [name, vm, lay] of views) {
    const needs = vm.nodes.filter((n) => n.kind === "role" && n.visual.needsYou);
    assert.ok(needs.length >= 6, `${name}: ${needs.length} roles need you`);
    const at = (motion) => S.buildScene(vm, lay, { width: 1000, height: 700, tf: G.identity(), motion });
    const full = at("full"), balanced = at("balanced");
    for (const n of needs) {
      const halo = full.items.find((it) => it.id === `halo-${n.id}`);
      assert.ok(halo?.loops?.some((l) => l.prop === "opacity" && l.to > l.from), `${name}: ${n.label} (${n.visual.key}) breathes at full`);
      const pulse = balanced.items.find((it) => it.id === `pulse-${n.id}`);
      assert.ok(pulse?.frames?.list.length >= 2, `${name}: ${n.label} (${n.visual.key}) blinks at balanced`);
    }
    for (const motion of ["low", "off"]) {
      const sc = at(motion);
      assert.ok(!sc.items.some((it) => it.loops?.length || it.frames) && sc.animated === 0, `${name}: still at ${motion}`);
    }
    // a hover fades the rest and stops their pulses, as before; fog (depth) only makes them fainter
    const other = vm.nodes.find((n) => n.kind !== "user" && !n.visual.needsYou && lay.pos.has(n.id));
    if (!other) continue;
    const hov = S.buildScene(vm, lay, { width: 1000, height: 700, tf: G.identity(), motion: "full", hover: other.id });
    const far = needs.find((n) => ![...(vm.neighbors.get(other.id) ?? [])].includes(n.id) && n.id !== other.id);
    if (far) assert.ok(!hov.items.find((it) => it.id === `halo-${far.id}`)?.loops?.length, `${name}: a faded ${far.label} stays still`);
  }
  // the legend says which states pulse: each of them does
  for (const s of M.legendEntries(vmA, true).states.filter((x) => x.pulse)) assert.ok(M.STATE_STYLE[s.key].halo && M.STATE_STYLE[s.key].needsYou, `${s.key}: pulses as the legend says`);
});

test("2026-11-13: depth: a brighter canvas than before, so the shadows read, and a bowl darker at the bottom than at its lit wall", () => {
  const lum = (h) => [1, 3, 5].reduce((t, i) => t + parseInt(h.slice(i, i + 2), 16), 0) / 3;
  assert.ok(lum(S.DEPTH_BG.from) > lum("#29364b") + 10 && lum(S.DEPTH_BG.to) > lum("#142333") + 8, "brighter than the 2026-11-12 canvas");
  const pa = D.projectLayout(global, L.layoutGraph(global), D.camera("tilt"));
  const sc = S.buildScene(global, pa, { width: 1000, height: 700, tf: G.identity(), motion: "off" });
  const bg = sc.items.find((it) => it.id === "bg");
  assert.ok(bg.bg.from === S.DEPTH_BG.from && bg.bg.to === S.DEPTH_BG.to, "the depth canvas");
  // a globe's shadow core is clearly darker than the canvas round it
  const sh = sc.items.filter((it) => it.id.startsWith(`shadow-c-${A}-`)), core = opacityOf(sh.map((it) => it.bg.color));
  assert.ok(core > 0.4, `a globe's shadow: ${core.toFixed(2)} dark at its middle`);
  for (const cam of [D.camera("tilt"), D.camera("tilt", 0, D.orbitBy("tilt", null, 0.4, 0.4, true))]) {
    const pb = D.projectLayout(alpha, L.layoutGraph(alpha), cam), fr = pb.bowl.frame, spot = SP.bowlSpot(fr), pole = SP.bowlProject(fr, fr.pole);
    assert.ok(lum(SP.bowlColorAt(fr, spot.x, spot.y, null)) > lum(SP.bowlColorAt(fr, pole.x * 0.99, pole.y * 0.99, null)) + 15, "the lit wall well above the bottom");
    // the inside hides the floor behind it: its base is opaque
    const s2 = S.buildScene(alpha, pb, { width: 1000, height: 700, tf: G.identity(), motion: "off" });
    assert.ok(alphaOf(s2.items.find((it) => it.id === "bowl-in").bg.color) === 1, "an opaque inside");
  }
});

// The app interrupts a render past a wall-clock budget: about 2,800 path commands never failed, 3,500 sometimes did
// ("This view could not be re-rendered", interrupted at paintPath). 2026-11-13 (one light, fine depth caps, the edges'
// shadows): the fixture's per-shoal scenes at most 1,161 (alpha) and 830 (beta), its global depth scene 1,724; a live
// group's bowl about 30 more and its global scene about 280 more. Later that day (every shadow a smooth stack, a shadow
// for every role on a globe): the fixture's bowls at most 1,358 and 967, its global scene 2,054 (2,108 at the canvas
// fit, zoomed in); with one world point per node and the roles' wall shadows cast: 1,376, its global scene 2,004 (2,110
// at the fit and 1.6x). Each is held under that line with room for a live group's extra: a bowl to 1,450, the global
// scene to 2,300, and every scene, at any zoom the fit can pick, to RENDER_CEILING.
const BUDGET = { shoal: 1450, global: 2300 };
const RENDER_CEILING = 2800;
test("2026-11-13: the render budget: the per-shoal scene at most 1,450 path commands, the global depth scene at most 2,300", () => {
  const DEG = Math.PI / 180, total = (sc) => cmdCount(sc.items.filter((it) => it.t === "path"));
  for (const [vm, before] of [[alpha, BUDGET.shoal], [M.buildModel(doc, B), BUDGET.shoal]]) {
    const la = L.layoutGraph(vm);
    for (const [ox, oy] of [[0, 0], [-24, -8], [80, 40], [-40, 0], [120, 0], [0, 60], [0, -30], [120, 60], [-40, -30], [30, 24], [8, 16], [-8, -16]]) {
      for (const name of ["tilt", "iso"]) {
        const pa = D.projectLayout(vm, la, D.camera(name, 0, D.orbitBy(name, null, ox * DEG, oy * DEG, true)));
        const n = total(S.buildScene(vm, pa, { width: 1400, height: 860, tf: G.identity(), motion: "full" }));
        assert.ok(n <= before, `${vm.view} ${name} ${ox},${oy}: ${n} path commands (at most ${before})`);
      }
    }
  }
  // global depth: each globe's grid in cubic arcs (about 600 commands each as 96-point polylines), the scene 2750 before
  const la = L.layoutGraph(global);
  for (const cam of [D.camera("tilt"), D.camera("iso"), D.camera("iso", 0.6, { x: 0.7, y: 0.3 })]) {
    const pl = D.projectLayout(global, la, cam), sc = S.buildScene(global, pl, { width: 1400, height: 860, tf: G.identity(), motion: "full" });
    for (const c of pl.clusters) {
      const grid = sc.items.filter((it) => it.id.startsWith(`sphere-grid-${c.id}-`));
      assert.ok(grid.length === 2 && cmdCount(grid) <= 60, `${c.id}: the grid in ${cmdCount(grid)} commands`);
      // the arcs are the circles they were: every point on the globe's six circles, front and back meeting at its outline
      for (const g of c.globeGrid) for (const p of gridPoints(g.cmds)) {
        const nx = (p.x - c.x) / c.r, ny = (p.y - c.y) / c.r;
        assert.ok(nx * nx + ny * ny <= 1 + 2e-3, "on the globe");
      }
    }
    assert.ok(total(sc) <= BUDGET.global, `the global depth scene: ${total(sc)} path commands`);
  }
});

test("2026-11-13: the whole scene, global and per shoal, at the canvas fit and zoomed in, stays under the render ceiling", () => {
  // a shadow's layer count grows with its size on screen, so the ceiling is checked at the zoom the fit picks for a
  // small and a large canvas, and at the fit's largest zoom (1.6), with every motion element on
  const total = (sc) => cmdCount(sc.items.filter((it) => it.t === "path"));
  for (const vm of [global, alpha, M.buildModel(doc, B)]) {
    const la = L.layoutGraph(vm);
    for (const cam of [D.camera("iso"), D.camera("tilt"), D.camera("iso", 0.6, D.orbitBy("iso", null, 0.7, 0.3, !vm.global))]) {
      const pl = D.projectLayout(vm, la, cam);
      for (const size of [{ width: 900, height: 640 }, { width: 1800, height: 1100 }]) {
        const fit = S.fitScene(vm, pl, size, { pad: 24, top: 48, kMax: 1.6 });
        for (const tf of [fit, { ...fit, k: 1.6 }]) {
          const n = total(S.buildScene(vm, pl, { ...size, tf, motion: "full" }));
          assert.ok(n <= RENDER_CEILING, `${vm.view} ${cam.name} ${size.width}px at zoom ${tf.k.toFixed(2)}: ${n} path commands (at most ${RENDER_CEILING})`);
        }
      }
    }
  }
});

// 2026-11-13: the edges' shadows are physical. An edge's 3D path is its arrow's curve lifted onto each point's line of
// sight at a depth between its ends' (depth.js shade); each point casts where the one light's ray through it meets the
// surface (the floor; the bowl's inner wall), and the shadow is drawn through those points, clipped where the surface is
// not seen. (Before, the arrow's screen curve was carried by its ends' shadow offsets: an edge to you, whose end floats
// far off the wall, threw a distorted copy that matched no arrow.)
const shadowScenes = () => {
  const DEG = Math.PI / 180, out = [];
  const lg = L.layoutGraph(global);
  for (const cam of [D.camera("iso"), D.camera("tilt"), D.camera("iso", 0.6, { x: 0.7, y: 0.3 })]) out.push([global, D.projectLayout(global, lg, cam), cam.name]);
  for (const vm of [alpha, M.buildModel(doc, B)]) {
    const la = L.layoutGraph(vm);
    for (const [ox, oy] of [[0, 0], [-24, -8], [40, 30], [120, 60], [0, -30]]) out.push([vm, D.projectLayout(vm, la, D.camera("iso", 0, D.orbitBy("iso", null, ox * DEG, oy * DEG, true))), `${ox},${oy}`]);
  }
  return out.map(([vm, pl, at]) => {
    const size = { width: 1400, height: 860 }, tf = S.fitScene(vm, pl, size, { pad: 24, top: 48, kMax: 1.6 });
    return { vm, pl, at: `${vm.view} ${at}`, tf, sc: S.buildScene(vm, pl, { ...size, tf, motion: "off" }) };
  });
};
const sub3 = (a, b) => ({ x: a.x - b.x, y: a.y - b.y, z: a.z - b.z }), dot3 = (a, b) => a.x * b.x + a.y * b.y + a.z * b.z;
const onRay3 = (Lp, q, w, tol = 1e-6) => {
  const u = sub3(q, Lp), v = sub3(w, Lp), cr = { x: u.y * v.z - u.z * v.y, y: u.z * v.x - u.x * v.z, z: u.x * v.y - u.y * v.x };
  return Math.hypot(cr.x, cr.y, cr.z) / (Math.hypot(u.x, u.y, u.z) * Math.hypot(v.x, v.y, v.z)) < tol && dot3(u, v) >= dot3(u, u) - 1e-9;
};

// every shadow drawn belongs to something drawn: an edge drawn, a node drawn, a globe or the bowl
const shadowIds = (it) => it.t === "path" && /^(edge-shadow|shadow-|bowl-shadow-|stem-shadows)/.test(it.id);
test("2026-11-13: every shadow drawn has its caster drawn: no shadow of a hidden, faded or filtered-out edge, role or seat", () => {
  const scenes = shadowScenes().map((s) => ({ ...s, label: s.at }));
  // a hover fades every edge not at the hovered node (faded edges cast none), and a hidden role and its edges are gone
  const role = `${A}:core`, hid = M.buildModel(doc, A, { hidden: [role] }), hg = M.buildModel(doc, "global", { hidden: [role] });
  const isHidden = (vm) => vm === hid || vm === hg;
  for (const vm of [hid, hg]) {
    const pl = D.projectLayout(vm, L.layoutGraph(vm), D.camera("iso"));
    scenes.push({ vm, pl, label: `${vm.view} hidden`, sc: S.buildScene(vm, pl, { width: 1400, height: 860, tf: G.identity(), motion: "off" }) });
  }
  for (const vm of [alpha, global]) {
    const pl = D.projectLayout(vm, L.layoutGraph(vm), D.camera("iso")), hover = vm.nodes.find((n) => n.kind === "role" && (vm.neighbors.get(n.id)?.size ?? 0) > 0).id;
    scenes.push({ vm, pl, label: `${vm.view} hover`, hover, sc: S.buildScene(vm, pl, { width: 1400, height: 860, tf: G.identity(), motion: "off", hover }) });
  }
  for (const { vm, sc, label, hover } of scenes) {
    const ids = new Set(sc.items.map((it) => it.id)), drawnNode = (id) => sc.nodeScreen.has(id) && vm.byId.has(id);
    for (const cast of sc.edgeShadows) {
      const e = vm.edges.find((x) => x.id === cast.id), hit = sc.edgeHits.find((h) => h.id === cast.id);
      assert.ok(e && hit && drawnNode(e.src) && drawnNode(e.dst), `${label}: ${cast.id}: its edge and both ends drawn`);
      if (hover) assert.ok(e.src === hover || e.dst === hover, `${label}: ${cast.id}: a faded edge casts none`);
      // the edge itself is drawn: its line from its start (a plain stroke) or its ribbon (an edge at you, in the bowl)
      const line = sc.items.some((it) => it.id === `et-${e.id}` || (/^ec-/.test(it.id) && it.cmds.some((m) => m[0] === "M" && Math.hypot(m[1] - hit.c.p0.x, m[2] - hit.c.p0.y) < 1e-9)));
      assert.ok(line, `${label}: ${cast.id}: the edge is drawn`);
    }
    if (isHidden(vm)) assert.ok(!vm.byId.has(role) && !sc.edgeShadows.some((x) => x.id.includes(role)), `${label}: the hidden role's edges cast none`);
    for (const it of sc.items.filter(shadowIds)) {
      const id = it.id;
      let m;
      if (id.startsWith("edge-shadow") || id === "stem-shadows") continue; // the edges, above; the stems' poles end at their stems
      if ((m = id.match(/^shadow-c-(.+)-\d+$/))) assert.ok(ids.has(`sphere-body-${m[1]}`) || ids.has("bowl-in"), `${label}: ${id}: its globe or bowl drawn`);
      else if ((m = id.match(/^shadow-[nr]-(.+)-\d+$/))) assert.ok(drawnNode(m[1]), `${label}: ${id}: its node drawn`);
      else if (id.startsWith("bowl-shadow-")) assert.ok(sc.items.some((x) => x.id.startsWith("you-glass-body-")), `${label}: ${id}: you drawn`);
      else assert.fail(`${label}: ${id}: a shadow with no known caster`);
    }
  }
});

// node items: what draws a node, its label and its badges (depth mode adds `under-`, the disc that keeps shadows off it)
const NODE_ITEM = /^(under-|halo-|halo-in-|ring-|pulse-|role-shade-|body-|core-|poly-|polyline-|hatch-|dash-|spin-|you-glass-|label-|hosttag-|grant-|badge-)/;
const EDGE_ITEM = /^(ek-|eg-|ec-|etk-|etg-|et-|eak-|ea-)/;
test("2026-11-13: every shadow paints under every node, edge and label, in the global view and in the bowl", () => {
  let seen = 0;
  for (const { sc, at } of shadowScenes()) {
    const shadows = sc.items.map((it, i) => (shadowIds(it) ? i : -1)).filter((i) => i >= 0);
    const over = sc.items.map((it, i) => (NODE_ITEM.test(it.id) || EDGE_ITEM.test(it.id) ? i : -1)).filter((i) => i >= 0);
    assert.ok(over.length, `${at}: nodes drawn`);
    if (!shadows.length) continue; // 2026-11-14: only the globes', the bowl's and yours remain, and yours can be out of sight
    seen++;
    assert.ok(Math.max(...shadows) < Math.min(...over), `${at}: the last shadow (${sc.items[Math.max(...shadows)].id}) before the first node or edge (${sc.items[Math.min(...over)].id})`);
  }
  assert.ok(seen > 0, "some scene draws a shadow");
});

test("2026-11-13: a faint role never shows a shadow through it: an opaque disc of the surface under it, no shadow on it", () => {
  // beta's archived role: parked, a faint body (a veil of the void at 60 percent of its opacity). 2026-11-14: it casts
  // no shadow of its own; where yours reaches it, it stands on an opaque disc
  const beta = M.buildModel(doc, B), id = `${B}:archive`;
  assert.ok(vis(beta, id).fill === 0 && vis(beta, id).opacity < 0.6, "the fixture's parked role is faint");
  for (const cam of [D.camera("iso"), D.camera("tilt")]) {
    const pa = D.projectLayout(beta, L.layoutGraph(beta), cam), sc = S.buildScene(beta, pa, { width: 1400, height: 860, tf: G.identity(), motion: "off" });
    const under = sc.items.findIndex((it) => it.id === `under-${id}`), body = sc.items.findIndex((it) => it.id === `body-${id}`);
    assert.ok(!sc.items.some((it) => it.id.startsWith(`shadow-r-${id}-`)), `${cam.name}: no shadow of its own`);
    if (under < 0) continue;
    assert.ok(under < body && sc.items[under].t === "box", `${cam.name}: a disc under its body`);
    const u = sc.items[under], s = sc.nodeScreen.get(id);
    assert.ok(Math.abs(u.w / 2 - s.r) < 1e-9 && Math.abs(u.x + u.w / 2 - s.x) < 1e-9 && Math.abs(u.y + u.h / 2 - s.y) < 1e-9 && u.radius === u.w / 2, `${cam.name}: the size of its body`);
    assert.ok(alphaOf(u.bg) === 1, `${cam.name}: opaque`);
    // the color of the inside there with no shadow on it
    const fr = pa.bowl.frame, Rs = pa.bowl.R, b = S.bowlHostAt(fr, pa.bands, s.x / Rs, s.y / Rs);
    const surf = SP.bowlColorAt(fr, s.x / Rs, s.y / Rs, b ? b.color ?? M.PASTELS[(b.index + 2) % M.PASTELS.length] : null);
    assert.equal(u.bg.slice(0, 7), surf, `${cam.name}: the inside's own color there`);
  }
  // a node no shadow reaches stands on nothing more: the flat view has no discs at all
  const flat = S.buildScene(alpha, L.layoutGraph(alpha), { width: 1400, height: 860, tf: G.identity(), motion: "off" });
  assert.ok(!flat.items.some((it) => it.id.startsWith("under-")), "flat: no discs");
  assert.ok(S.shadowReaches([{ kind: "ellipse", c: { x: 0, y: 0 }, a: { x: 10, y: 0 }, b: { x: 0, y: 5 } }], { x: 12, y: 0 }, 3), "a disc an ellipse reaches");
  assert.ok(!S.shadowReaches([{ kind: "line", pts: [{ x: 0, y: 0 }, { x: 100, y: 0 }], w: 3 }], { x: 50, y: 10 }, 5), "and one a stroke misses");
});

test("2026-11-13: more of the bowl's outside from the side: the near wall cut up to 26 degrees past the last cut, the far wall 29 past the equator", () => {
  const DEG = Math.PI / 180;
  assert.ok(Math.abs(SP.CUT_MARGIN_MAX - 26 * DEG) < 1e-12 && Math.abs(SP.BOWL_FAR_EXTRA - 29 * DEG) < 1e-12 && Math.abs(SP.CUT_MARGIN_FRONT - 17 * DEG) < 1e-12);
  // the opening view is unchanged, and there the outer wall shows about 25 degrees (17 before)
  const home = D.camera("iso");
  assert.ok(D.bowlTilt(home) === D.BOWL_HOME_TILT && D.bowlTurn(home) === D.BOWL_HOME_TURN, "the opening view");
  const fr = SP.bowlFrame(D.bowlTilt(home), SP.BOWL_DIST, D.bowlTurn(home));
  assert.ok(fr.cutMargin > 24 * DEG && fr.cutMargin <= 26 * DEG, `at the opening view: ${(fr.cutMargin / DEG).toFixed(1)} degrees`);
  for (const [ox, oy] of [[0, 0], [-20, 0], [20, 0], [0, 30], [0, -30], [120, 60], [40, 30], [-120, -60]]) {
    const cam = D.camera("iso", 0, D.orbitBy("iso", null, ox * DEG, oy * DEG, true)), f = SP.bowlFrame(D.bowlTilt(cam), SP.BOWL_DIST, D.bowlTurn(cam));
    // never past the most, eased in from the front, and held so the bottom stays well inside the opening
    const off = Math.acos(-f.pole.z), most = SP.CUT_MARGIN_FRONT + (SP.CUT_MARGIN_MAX - SP.CUT_MARGIN_FRONT) * SP.sideOf(off);
    assert.ok(f.cutMargin <= most + 1e-9 && f.cutMargin >= SP.CUT_MARGIN_MIN, `${ox},${oy}: ${(f.cutMargin / DEG).toFixed(1)} degrees`);
    assert.ok(SP.bowlSeen(f, f.pole) <= SP.BOWL_POLE_SEEN + 1e-6, `${ox},${oy}: the bottom inside the opening`);
    if (f.cutMargin < most - 1e-6) assert.ok(Math.abs(SP.bowlSeen(f, f.pole) - SP.BOWL_POLE_SEEN) < 1e-3, `${ox},${oy}: held only where the bottom would come near the rim`);
    // the far wall rises to 29 degrees past the equator
    const rims = Array.from({ length: 72 }, (_, j) => SP.rimTheta(f, (2 * Math.PI * j) / 72));
    assert.ok(Math.abs(Math.max(...rims) - (Math.PI / 2 + SP.BOWL_FAR_EXTRA)) < 0.01, `${ox},${oy}: the far rim`);
  }
  // and every role is placed where the inside is seen, clear of the others and of you, at the opening view
  for (const vm of [alpha, M.buildModel(doc, B)]) {
    const pa = D.projectLayout(vm, L.layoutGraph(vm), home), f = pa.bowl.frame, sc = S.buildScene(vm, pa, { width: 1400, height: 860, tf: G.identity(), motion: "off" });
    const ns = vm.nodes.filter((n) => n.kind === "role" || n.kind === "user").map((n) => [n, sc.nodeScreen.get(n.id)]);
    for (const [n] of ns.filter(([x]) => x.kind === "role")) {
      const s = pa.surfaceOf.get(n.id), u = SP.bowlPoint(f, s.theta, s.phi);
      assert.ok(SP.bowlSeen(f, u) <= 1.005 && SP.bowlKept(f, u), `${vm.view}: ${n.label} seen through the opening`);
    }
    for (let i = 0; i < ns.length; i++) for (let j = i + 1; j < ns.length; j++) {
      const [a, p] = ns[i], [b, q] = ns[j];
      assert.ok(Math.hypot(p.x - q.x, p.y - q.y) > p.r + q.r, `${vm.view}: ${a.label ?? "you"} and ${b.label ?? "you"} apart`);
    }
  }
});

// 2026-11-13: one point in the world per caster. A role on a globe was drawn at an orthographic offset from its globe's
// projected middle (up to 70 layout px from where its world point projects), and in the bowl at its surface point while
// its edges were lifted to a depth off the wall; each edge, drawn from there, was lifted into the world away from the
// node its shadow should meet, and in the bowl a role's "shadow" was a contact mark at the role, not a cast. The
// maintainer's screenshot: arrow shadows ending in empty floor beside the role shadows of the roles they join. Now every
// node has one world point (`projectLayout`'s `world`): it is drawn where that projects, its edges are lifted to it,
// and its shadow is cast from it (`shade.ball`) at the radius it is drawn with, so an arrow's shadow ends in its nodes'.
// How far outside an ellipse (middle c, conjugate semi-axes a, b) a point lies, in px along the ray from its middle (an
// upper bound on the distance to it; 0 inside)
const outsideEllipse = (c, a, b, p) => {
  const det = a.x * b.y - a.y * b.x, x = p.x - c.x, y = p.y - c.y, rho = Math.hypot((x * b.y - y * b.x) / det, (a.x * y - a.y * x) / det);
  return rho <= 1 ? 0 : Math.hypot(x, y) * (1 - 1 / rho);
};
test("2026-11-13: every node has one world point: drawn where it projects, its shadow's middle its cast (yours), its edges lifted to it", () => {
  for (const { vm, pl, at, tf, sc } of shadowScenes()) {
    const k = tf.k, Sc = (p) => G.toScreen(tf, p), toLay = (q) => ({ x: (q.x - tf.tx) / k, y: (q.y - tf.ty) / k }), sh = pl.shade;
    const unit = vm.global ? 1 : pl.bowl.R; // the world's unit in layout units (the bowl's world is in sphere radii)
    let shadows = 0;
    for (const [id, w] of pl.world) {
      // drawn where its world point projects
      const p = pl.pos.get(id), q = sh.screen(w);
      assert.ok(Math.hypot(p.x - q.x, p.y - q.y) < 1e-9, `${at}: ${id}: drawn where its world point projects`);
      // lifted from where it is drawn, at its depth, it is its world point again
      const X = sh.lift(p, sh.depthOf.get(id));
      if (X && Number.isFinite(sh.depthOf.get(id))) assert.ok(Math.hypot(X.x - w.x, X.y - w.y, X.z - w.z) * unit < 1e-6, `${at}: ${id}: lifted, its world point`);
      // its shadow, when drawn: a ball at its world point, of the radius it is drawn with, cast by the one light; its
      // middle the cast of that point (shadowOf), where its edges' shadows end
      const drawn = sc.nodeShadows.get(`r-${id}`) ?? sc.nodeShadows.get(`n-${id}`), so = pl.shadowOf.get(id);
      if (!drawn) continue;
      shadows++;
      assert.ok(so && Math.hypot(Sc(so).x - drawn.c.x, Sc(so).y - drawn.c.y) < 1e-6, `${at}: ${id}: its shadow's middle is its world point's cast`);
      const n = vm.byId.get(id), r = sc.nodeScreen.get(id).r;
      if (n.kind === "user" && !vm.global) continue; // your shadow in the bowl: sphere.js bowlShadow, checked elsewhere
      const ball = sh.ball(w, r / (k * pl.fOf.get(id)));
      assert.ok(ball && Math.hypot(ball.a.x * k - drawn.core.a.x, ball.a.y * k - drawn.core.a.y) < 1e-6 && Math.hypot(ball.b.x * k - drawn.core.b.x, ball.b.y * k - drawn.core.b.y) < 1e-6, `${at}: ${id}: the shadow of the ball it is drawn as`);
      // a higher caster: a paler, softer shadow (the global view's castShadow law; the bowl's wallShadowTone)
      const higher = vm.global ? sh.ball({ ...w, z: w.z + 100 }, 10) : sh.ball({ x: w.x * 0.8, y: w.y * 0.8, z: w.z * 0.8 }, 10);
      if (higher) assert.ok(higher.peak < ball.peak && higher.soft >= ball.soft, `${at}: ${id}: higher, paler and softer`);
    }
    // 2026-11-14: of the nodes, only you cast a shadow
    assert.ok(shadows <= 1 && (!vm.global || shadows === 1), `${at}: ${shadows} node shadows drawn`);
    // every arrow is the projection of its 3D path: each point of its curve, lifted at the depth between its ends',
    // projects back onto it; and its ends, lifted, are on its nodes' balls (the standoff apart at the arrowhead)
    for (const { id, c } of sc.edgeHits) {
      const e = vm.edges.find((x) => x.id === id), d0 = sh.depthOf.get(e.src), d1 = sh.depthOf.get(e.dst);
      if (!Number.isFinite(d0) || !Number.isFinite(d1) || e.src === e.dst) continue;
      for (let i = 0; i <= 20; i++) {
        const t = i / 20, q = G.pointAt(c, t), X = sh.lift(toLay(q), d0 + (d1 - d0) * t), p = Sc(sh.screen(X));
        assert.ok(Math.hypot(p.x - q.x, p.y - q.y) < 1, `${at}: ${id} t=${t}: the arrow is its 3D path's projection`);
      }
      const len = Math.hypot(Sc(pl.pos.get(e.dst)).x - Sc(pl.pos.get(e.src)).x, Sc(pl.pos.get(e.dst)).y - Sc(pl.pos.get(e.src)).y);
      for (const [end, pt, d, off] of [[e.src, c.p0, d0, S.EDGE_STANDOFF.src], [e.dst, c.p3, d1, S.EDGE_STANDOFF.dst]]) {
        // (geom.js edgeCurve trims a short edge by at most 45 percent of its length)
        const w = pl.world.get(end), X = sh.lift(toLay(pt), d), want = Math.min(sc.nodeScreen.get(end).r + off, 0.45 * len);
        // (in the bowl an end the wall would hide is held just in front of it, nearer the camera than its node's depth)
        const held = !vm.global && Math.hypot(X.x, X.y, X.z) > 1 - 2 * SP.BOWL_LIFT_CLEAR;
        if (held) continue;
        assert.ok(Math.abs(Math.hypot(X.x - w.x, X.y - w.y, X.z - w.z) * unit * pl.fOf.get(end) * k - want) < 1e-6, `${at}: ${id}: its end on ${end}'s ball`);
      }
    }
  }
});

test("2026-11-13: in the bowl, what the wall shades casts nothing: no shadow across the bowl from under the lip", () => {
  const DEG = Math.PI / 180, dot = (a, b) => a.x * b.x + a.y * b.y + a.z * b.z;
  // over the kept wall, at the opening view and orbited round (where the lip's shade is wide): where the wall faces the
  // light and the light's ray to it comes in through the opening (inRimShade's test, the entry point not kept), a ball
  // just inside it is lit; where that ray would come through kept wall (the lip's shade), the ball is unlit. Counted
  // clear of the shade's edge (0.05) and of grazing light (the ball's inward offset moves a grazing ray's entry point a
  // long way round the sphere): all of the open wall lit, nearly all of the shaded wall unlit
  const n = { open: 0, openLit: 0, blocked: 0, blockedUnlit: 0 };
  for (const [ox, oy] of [[0, 0], [40, 30], [120, 60], [0, -30]]) {
    const cam = D.camera("iso", 0, D.orbitBy("iso", null, ox * DEG, oy * DEG, true)), fr = SP.bowlFrame(D.bowlTilt(cam), SP.BOWL_DIST, D.bowlTurn(cam)), at = `${ox},${oy}`;
    // the bottom is lit through the opening, and so is the middle (orbited far round the side the cut keeps more wall
    // on the light's side, and the bottom goes into the lip's shade)
    if (Math.abs(ox) <= 40) assert.ok(SP.bowlLit(fr, { x: 0.98 * fr.pole.x, y: 0.98 * fr.pole.y, z: 0.98 * fr.pole.z }) && SP.bowlLit(fr, { x: 0, y: 0, z: 0 }), `${at}: the bottom and the middle are lit`);
    for (let i = 0; i < 1000; i++) {
      const u = SP.bowlPoint(fr, Math.acos(1 - 2 * ((i + 0.5) / 1000)), i * 2.39996), q = { x: 0.97 * u.x, y: 0.97 * u.y, z: 0.97 * u.z };
      if (!SP.bowlKept(fr, u)) continue;
      const l = SP.bowlLightDir(fr, u), uL = dot(u, l);
      if (uL >= -0.15) continue;
      const fold = { x: u.x - 2 * uL * l.x, y: u.y - 2 * uL * l.y, z: u.z - 2 * uL * l.z }, margin = dot(fold, fr.cut.n) - fr.cut.h, lit = SP.bowlLit(fr, q);
      assert.equal(margin > 0, !SP.inRimShade(fr, u), `${at}: inRimShade is the lip blocking the ray`);
      if (margin > 0.05) { n.open++; n.openLit += lit ? 1 : 0; } else if (margin < -0.05) { n.blocked++; n.blockedUnlit += lit ? 0 : 1; }
      // a ball casts only where it is lit, and its shadow is on the kept wall, seen
      const sh = SP.wallShadow(fr, q, 0.05);
      if (!lit) assert.equal(sh, null, `${at}: no shadow from the lip's shade`);
      if (sh) assert.ok(SP.bowlKept(fr, sh.c) && SP.bowlSeen(fr, sh.c) <= 1 && Math.abs(Math.hypot(sh.c.x, sh.c.y, sh.c.z) - 1) < 1e-9, `${at}: on the inside, seen`);
    }
  }
  assert.ok(n.open > 1000 && n.openLit === n.open, `every open wall point lit: ${n.openLit} of ${n.open}`);
  assert.ok(n.blocked > 100 && n.blockedUnlit >= 0.95 * n.blocked, `the shaded wall unlit: ${n.blockedUnlit} of ${n.blocked}`);
  // the shade's law: a ball on the wall throws a darker, sharper shadow than you, floating well off it
  const low = SP.wallShadowTone(0.05), high = SP.wallShadowTone(0.5);
  assert.ok(low.peak > high.peak && low.soft < high.soft && Math.abs(high.soft - SP.YOU_SHADOW.soft) < 1e-9, "a shadow pales and softens with its caster's height");
  // and the scene: no edge shadow sample from an unlit point
  for (const { vm, pl, at, sc } of shadowScenes()) {
    if (vm.global) continue;
    for (const cast of sc.edgeShadows) for (const s of cast.samples) assert.ok(SP.bowlLit(pl.bowl.frame, s.X), `${at}: ${cast.id}: cast from a lit point`);
  }
});

test("2026-11-14: no edge, role or seat casts a shadow; the globes', the bowl's and yours remain", () => {
  const user = global.nodes.find((n) => n.kind === "user");
  for (const cam of [D.camera("iso"), D.camera("tilt")]) {
    const pl = D.projectLayout(global, L.layoutGraph(global), cam), sc = S.buildScene(global, pl, { width: 1000, height: 700, tf: G.identity(), motion: "off" });
    const ids = sc.items.map((it) => it.id);
    assert.ok(!ids.some((id) => id.startsWith("edge-shadow") || id.startsWith("shadow-r-")), `${cam.name}: no edge or role shadow`);
    assert.ok(!ids.some((id) => id.startsWith("shadow-n-") && !id.startsWith(`shadow-n-${user.id}-`)), `${cam.name}: no seat shadow`);
    for (const c of pl.clusters) assert.ok(ids.some((id) => id.startsWith(`shadow-c-${c.id}-`)), `${cam.name}: ${c.id}'s shadow`);
    assert.ok(ids.some((id) => id.startsWith(`shadow-n-${user.id}-`)), `${cam.name}: your shadow`);
    const pa = D.projectLayout(alpha, L.layoutGraph(alpha), cam), sb = S.buildScene(alpha, pa, { width: 1000, height: 700, tf: G.identity(), motion: "off" });
    const bids = sb.items.map((it) => it.id);
    assert.ok(!bids.some((id) => id.startsWith("edge-shadow") || id.startsWith("shadow-r-")), `${cam.name} bowl: no edge or role shadow`);
    assert.ok(bids.some((id) => id.startsWith("bowl-shadow-")), `${cam.name} bowl: your shadow on the inside`);
  }
});


test("2026-11-14: the global hub hovers over its shadow, the lowest globe clears the floor, and the bloom has no coarse bands", () => {
  const base = L.layoutGraph(global), user = global.nodes.find((n) => n.kind === "user");
  for (const name of ["iso", "tilt"]) {
    const pl = D.projectLayout(global, base, D.camera(name)), w = pl.world.get(user.id), p = pl.pos.get(user.id);
    const sh = pl.stems.find((s) => s.id === `n-${user.id}`).shadow;
    // 2026-11-15 (the maintainer): you float at the height halfway between the globes' middles, a little in front of the
    // hub toward the opening camera; not slid along the opening sightline (that put you hundreds of units aside, so any
    // turn drew you far from every globe)
    const zs = base.clusters.map((c) => pl.planes.find((q) => q.id === c.id).z);
    assert.ok(Math.abs(w.z - zs.reduce((t, v) => t + v, 0) / zs.length) < 1e-6, "you float halfway between the globes' heights");
    assert.ok(sh.y > p.y, "your shadow falls below you");
    const orbited = D.projectLayout(global, base, D.camera(name, 0.4, { x: 0.3, y: 0.2 }));
    assert.deepEqual(orbited.world.get(user.id), w, "orbiting cannot move the caster in the world");
    const old = D.project(pl.cam, base.pos.get(user.id), pl.planes.at(-1).z / 2);
    const hub = base.pos.get(user.id), Rm = base.clusters.reduce((t, c) => t + c.r * 0.92, 0) / base.clusters.length;
    const aside = Math.hypot(w.x - hub.x, w.y - hub.y);
    assert.ok(Math.abs(aside - D.YOU_FORWARD * Rm) < 1e-6 && aside < Rm, "only slightly in front of the hub, under one globe radius");
    const eye = D.eyeOf(pl.cam, pl.planes.at(-1).z / 2);
    assert.ok(Math.hypot(eye.x - w.x, eye.y - w.y) < Math.hypot(eye.x - hub.x, eye.y - hub.y), "in front: toward the opening camera");
    assert.ok(Math.abs(old.f - pl.scaleOf.get(user.id)) < 1e-6, "opening size preserved");
    for (let k = 0; k < 8; k++) {
      const turned = D.projectLayout(global, base, D.camera(name, (k * Math.PI) / 4, { x: 0.3 * Math.sin(k), y: 0.2 }));
      const u = turned.pos.get(user.id);
      const near = Math.min(...turned.clusters.map((c) => Math.hypot(c.x - u.x, c.y - u.y) - c.r));
      const far = Math.max(...turned.clusters.map((c) => Math.hypot(c.x - u.x, c.y - u.y)));
      const span = Math.max(...turned.clusters.flatMap((a) => turned.clusters.map((b) => Math.hypot(a.x - b.x, a.y - b.y))));
      assert.ok(near < 600 && far < Math.max(span, 400) * 1.6, `${name} turn ${k}: you stay among the globes (${Math.round(near)}, ${Math.round(far)})`);
    }
    for (const c of base.clusters) {
      const z = pl.planes.find((p) => p.id === c.id).z;
      assert.ok(z - c.r * 0.92 - pl.floorZ >= D.PLANE_GAP - 1e-6, "a full gap below each globe");
    }
    const sc = S.buildScene(global, pl, { width: 1400, height: 860, tf: G.identity(), motion: "off" });
    const bloom = sc.items.filter((it) => it.id.startsWith("bloom-"));
    assert.ok(bloom.length >= 8, "many fine bloom layers replace four bands (8 or more: fewer are needed where the canvas behind you is darker)");
    let c = SP.rgb8(SP.SHADOW_UNDER);
    for (const it of bloom) {
      const next = SP.blend8(c, SP.rgb8(it.bg.color), Math.round(alphaOf(it.bg.color) * 255));
      assert.ok(Math.max(...next.map((v, i) => Math.abs(v - c[i]))) <= 2, "no coarse 8-bit color jump");
      c = next;
    }
  }
});

test("2026-11-15: lite scene (renders near the native script deadline): half the glass contours, every shadow layer kept", () => {
  const pl = D.projectLayout(global, L.layoutGraph(global), D.camera("iso"));
  const full = S.buildScene(global, pl, { width: 1400, height: 860, tf: G.identity(), motion: "full" });
  const lite = S.buildScene(global, pl, { width: 1400, height: 860, tf: G.identity(), motion: "full", lite: true });
  const count = (sc, pre) => sc.items.filter((it) => it.id.startsWith(pre)).length;
  for (const pre of ["sphere-lit-"]) {
    assert.ok(count(lite, pre) > 0 && count(lite, pre) <= Math.ceil(count(full, pre) / 2) + 1, `${pre} about halved`);
  }
  // halving the shadows drew coarse rings (the maintainer, 2026-11-15): lite keeps every shadow layer
  assert.equal(count(lite, "shadow-c-"), count(full, "shadow-c-"), "every shadow layer kept");
  assert.ok(lite.items.length < full.items.length, "a lighter scene");
  assert.equal(SP.sphereShade("t", 0, 0, 1, "#50d090", 1, false, SP.LIGHT, true).paths.length, SP.STEPS / 2);
  const src = readFileSync(join(MOD, "main.js"), "utf8");
  assert.match(src, /const LITE_MS = 40;/, "renders of 40 ms or more");
  assert.match(src, /const LITE_WARMUP = 3;/, "after the first three, which build the caches");
  assert.match(src, /this\.slowInRow >= 2\) this\.lite = true/, "two in a row turn lite on");
  assert.match(src, /lite: !!this\.lite/, "the scene is told");
});

test("2026-11-15: you can be dragged: along the floor under the pointer, and up and down, kept above the floor", () => {
  const base = L.layoutGraph(global), user = global.nodes.find((n) => n.kind === "user");
  const pl = D.projectLayout(global, base, D.camera("iso"));
  const w = pl.world.get(user.id), s = pl.pos.get(user.id);
  // the plane under the pointer: the layout point you are drawn at, at your height, is your own world point
  const back = D.planePointAt(pl, s, w.z);
  assert.ok(Math.hypot(back.x - w.x, back.y - w.y) < 1e-6, "the point under the pointer at your height is you");
  // moved by an offset, your world point moves by it, and you are drawn where it projects
  const moved = D.projectLayout(global, base, D.camera("iso"), { youOffset: { x: 60, y: -40, z: 50 } }), w2 = moved.world.get(user.id);
  assert.ok(Math.abs(w2.x - w.x - 60) < 1e-6 && Math.abs(w2.y - w.y + 40) < 1e-6 && Math.abs(w2.z - w.z - 50) < 1e-6, "moved in all three");
  const p2 = D.project(moved.cam, w2, w2.z - moved.mid);
  assert.ok(Math.hypot(p2.x - moved.pos.get(user.id).x, p2.y - moved.pos.get(user.id).y) < 1e-6, "drawn where it is");
  assert.ok(D.heightPx(pl, w) > 0, "up is up the screen");
  const low = D.projectLayout(global, base, D.camera("iso"), { youOffset: { x: 0, y: 0, z: -1e6 } });
  assert.ok(low.world.get(user.id).z > low.floorZ, "never through the floor");
  // the shadow follows: cast from where you now are
  const sh = moved.stems.find((st) => st.id === `n-${user.id}`).shadow;
  assert.ok(Math.hypot(sh.at.x - w2.x, sh.at.y - w2.y) > 0 && sh.h > 0, "your shadow is cast from your new place");
});

// the mod's own input methods, run on a bare view: main.js imports the app's modules, so its class cannot be loaded here
const mainMethods = (names, scope) => {
  const src = readFileSync(join(MOD, "main.js"), "utf8"), out = {};
  for (const name of names) {
    const [, params, body] = src.match(new RegExp(`\\n  ${name}\\(([^)]*)\\) \\{\\n([\\s\\S]*?)\\n  \\}\\n`)) ?? assert.fail(`main.js has no ${name}`);
    out[name] = new Function(...Object.keys(scope), `return function ${name}(${params}) {\n${body}\n}`)(...Object.values(scope));
  }
  return out;
};

test("2026-12-07: a shoal can be dragged like you: its globe, roles, edges, name and shadow, and nothing else", () => {
  const base = L.layoutGraph(global), cam = D.camera("iso", 0, null, true), see = (off) => D.projectLayout(global, base, cam, { shoalOffsets: off && D.offsetsOf(off) });
  const at0 = see(null), d = { x: 120, y: -70, z: 60 }, at1 = see({ [B]: d }), near = (a, b, t = 1e-6) => Math.hypot(a.x - b.x, a.y - b.y, (a.z ?? 0) - (b.z ?? 0)) < t;
  const plus = (w) => ({ x: w.x + d.x, y: w.y + d.y, z: w.z + d.z }), glob = (pl, id) => pl.clusters.find((c) => c.id === id);
  // the world: the globe and its roles by the offset, every other node not at all; the camera and the floor stay
  assert.ok(near(at1.globeAt.get(B), plus(at0.globeAt.get(B))) && near(at1.globeAt.get(A), at0.globeAt.get(A)));
  for (const n of global.nodes) assert.ok(near(at1.world.get(n.id), n.shoal === B ? plus(at0.world.get(n.id)) : at0.world.get(n.id)), `${n.id}`);
  assert.deepEqual([at1.cam, at1.mid, at1.floorZ, at1.light], [at0.cam, at0.mid, at0.floorZ, at0.light]);
  // drawn where they now are: every role inside its globe's outline, its satellites by it, the globe's shadow cast from it
  for (const n of global.nodes.filter((x) => x.kind === "role")) {
    const p = at1.pos.get(n.id), c = glob(at1, n.shoal), q = D.project(at1.cam, at1.world.get(n.id), at1.world.get(n.id).z - at1.mid);
    assert.ok(near(p, q) && Math.hypot(p.x - c.x, p.y - c.y) <= c.r * 1.02, `${n.id} on its globe`);
    for (const s of at1.sats.filter((x) => x.owner === n.id)) assert.ok(Math.hypot(s.x - p.x, s.y - p.y) < 90, `${s.id} by its role`);
  }
  const stem = (pl, id) => pl.stems.find((s) => s.id === `c-${id}`), cast = D.floorCast(at1.light, at1.globeAt.get(B), at1.floorZ);
  assert.ok(near(stem(at1, B).shadow.at, cast) && !near(stem(at1, B).shadow, stem(at0, B).shadow, 5) && near(stem(at1, A).shadow, stem(at0, A).shadow));
  const size = { width: 1400, height: 860 }, tf = S.fitScene(global, at0, size, { pad: 24, top: 48, kMax: 1.6 });
  const [sc0, sc1] = [at0, at1].map((pl) => S.buildScene(global, pl, { ...size, tf, motion: "full" }));
  const name = (sc, id) => sc.items.find((it) => it.id === `disc-label-${id}`), c1 = glob(at1, B);
  assert.ok(Math.abs(name(sc1, B).x + 180 - (c1.x * tf.k + tf.tx)) < 1e-6 && name(sc1, A).x === name(sc0, A).x, "its name over it");
  for (const e of global.edges) for (const [id, end] of [[e.src, "p0"], [e.dst, "p3"]]) {
    const q = sc1.edgeHits.find((x) => x.id === e.id).c[end], n = sc1.nodeScreen.get(id);
    assert.ok(Math.abs(Math.hypot(q.x - n.x, q.y - n.y) - n.r) < 4, `${e.id} ends at ${id}`);
  }
  // bounds: over the floor, not far over the top, not off behind the camera; and a drag goes on from the bound
  for (const off of [{ x: 0, y: 0, z: -1e6 }, { x: 0, y: 0, z: 1e6 }, { x: 1e6, y: 1e6, z: 0 }]) {
    const pl = see({ [B]: off }), g = pl.globeAt.get(B), c = base.clusters.find((x) => x.id === B);
    assert.ok(g.z - c.r * 0.92 > pl.floorZ && g.z < at0.globeAt.get(B).z + 800 && Math.hypot(g.x, g.y) < 4000, JSON.stringify(g));
    const back = pl.dragged.get(B);
    assert.ok(near(see({ [B]: back }).globeAt.get(B), g), "the offset it has is the one in bounds");
    assert.ok(finiteDeep(S.buildScene(global, pl, { ...size, tf, motion: "off" }).items));
  }
  // an entry for a shoal that is gone, or a broken one, does no harm
  for (const off of [{ "gone-20260101-000000": d }, { [B]: { x: "1", y: 0, z: 0 } }, { [B]: null }]) {
    const { pos, globeAt, dragged, clusters } = see(off);
    assert.deepEqual({ pos, globeAt, clusters, n: dragged.size }, { pos: at0.pos, globeAt: at0.globeAt, clusters: at0.clusters, n: 0 });
  }
  for (const v of [null, undefined, 3, "x", [d]]) assert.equal(D.offsetsOf(v).size, 0);

  // the pointer: what a press grips, a drag under it, shift up and down, a click still a click, y all back
  const store = {}, setShared = (k, v) => { store[k] = structuredClone(v); }, shared = (k) => store[k];
  const names = ["youOffset", "shoalOffsets", "dragged", "grip", "dragGrip", "putBack", "move", "release"];
  const m = mainMethods(names, { shared, setShared, YOU_KEY: "lattice.you", SHOALS_KEY: "lattice.shoals", offsetsOf: D.offsetsOf, planePointAt: D.planePointAt, heightPx: D.heightPx,
    panBy: G.panBy, hitNode: G.hitNode, hitTitle: G.hitTitle, hitGlobe: G.hitGlobe, hitDisc: G.hitDisc, hitHole: G.hitHole, hitEdge: G.hitEdge, itemOf: M.itemOf, SHOAL_CARD: M.SHOAL_CARD, BOARD_CARD: M.BOARD_CARD, GLOBE: S.GLOBE });
  const drilled = [], view = { ...m, vm: global, view: "global", tf, drag: false, press: null, hover: null, pinned: null, layouts: new Map([["global", { result: () => base }]]),
    seen(lay) { return D.projectLayout(this.vm, lay, cam, { youOffset: this.youOffset(), shoalOffsets: this.shoalOffsets() }); }, setHover() {}, boardUrl: () => null, drill: (id) => drilled.push(id) };
  const draw = () => { const sc = S.buildScene(global, view.lay, { ...size, tf: view.tf, motion: "off" }); Object.assign(view, { hits: sc.hits, satHits: sc.satHits, edgeHits: sc.edgeHits, discs: sc.discs }); return sc; };
  view.lay = view.seen(base);
  let sc = draw();
  const cx = { notify() {}, open_url() {} }, ev = (p, shift = false) => ({ position: p, local_position: p, modifiers: { shift } });
  const press = (p) => { view.press = { x: p.x, y: p.y, lx: p.x, ly: p.y, tf: { ...view.tf }, grip: view.grip(p) }; view.drag = false; };
  const disc = (id) => sc.discs.find((x) => x.id === id);
  // a point of B's globe with no node, on the front globe there
  const free = (id) => { const c = disc(id); for (let i = 0; i < 400; i++) { const a = i * 2.4, q = { x: c.x + c.r * 0.9 * Math.sqrt(i / 400) * Math.cos(a), y: c.y + c.r * 0.9 * Math.sqrt(i / 400) * Math.sin(a) }; if (G.hitGlobe(view.discs, q) === id && !G.hitNode(view.hits, q, 6) && !G.hitNode(view.satHits, q, 6) && !G.hitTitle(view.discs, q)) return q; } return assert.fail(id); };
  const p = free(B), g0 = view.lay.globeAt.get(B), before = { ...disc(B) };
  press(p);
  assert.equal(view.press.grip.shoal, B);
  view.move(ev({ x: p.x + 2, y: p.y + 1 }), cx);
  view.release(ev({ x: p.x + 2, y: p.y + 1 }), cx);
  assert.deepEqual([drilled, store], [[B], {}], "a click that shakes a little still drills in, and moves nothing");
  press(p);
  for (let i = 1; i <= 8; i++) view.move(ev({ x: p.x + 10 * i, y: p.y + 4 * i }), cx);
  sc = draw();
  assert.ok(Math.abs(view.lay.globeAt.get(B).z - g0.z) < 1e-9 && !near(view.lay.globeAt.get(B), g0, 20), "along the floor, at its height");
  assert.ok(Math.hypot(disc(B).x - before.x - 80, disc(B).y - before.y - 32) < 20, `the globe follows the pointer: ${(disc(B).x - before.x).toFixed(0)}, ${(disc(B).y - before.y).toFixed(0)}`);
  assert.deepEqual([view.tf, view.autoFit], [tf, false], "the canvas stays");
  view.release(ev({ x: p.x + 80, y: p.y + 32 }), cx);
  assert.deepEqual(drilled, [B], "a drag's end is no click");
  assert.deepEqual(Object.keys(store["lattice.shoals"]), [B], "kept in the shared state, by shoal");
  const g1 = view.lay.globeAt.get(B), p1 = free(B);
  press(p1);
  for (let i = 1; i <= 5; i++) view.move(ev({ x: p1.x, y: p1.y - 8 * i }, true), cx);
  const g2 = view.lay.globeAt.get(B), y1 = disc(B).y;
  sc = draw();
  assert.ok(g2.z > g1.z + 10 && near({ ...g2, z: 0 }, { ...g1, z: 0 }) && Math.abs(disc(B).y - y1 + 40) < 8, "shift: straight up, under the pointer");
  view.release(ev(p1), cx);
  // by a role on it and by its name too; an outside seat and the empty canvas pan, you drag you
  const role = sc.hits.find((h) => global.byId.get(h.id).shoal === B && global.byId.get(h.id).kind === "role" && G.hitNode(sc.hits, h, 4) === h.id), title = disc(B).title;
  assert.deepEqual([view.grip(role).shoal, view.grip({ x: title.x + title.w / 2, y: title.y + 4 }).shoal], [B, B]);
  const user = global.nodes.find((n) => n.kind === "user");
  assert.equal(view.grip(sc.nodeScreen.get(user.id)).you, user.id);
  const corner = { x: 4, y: 4 };
  assert.equal(view.grip(corner), null);
  press(corner);
  view.move(ev({ x: 34, y: 24 }), cx);
  assert.deepEqual([view.tf.tx - tf.tx, view.tf.ty - tf.ty], [30, 20], "a press on the empty canvas pans");
  view.release(ev({ x: 34, y: 24 }), cx);
  // y: everything back, you and every shoal; and flat, a press on a disc grips nothing
  view.putBack(cx);
  assert.deepEqual([view.lay.globeAt, view.lay.pos], [at0.globeAt, at0.pos]);
  view.lay = base;
  assert.equal(view.grip(p), null);
  const src = readFileSync(join(MOD, "main.js"), "utf8");
  assert.match(src, /grip: this\.grip\(lp\)/);
  assert.match(src, /k === "y"\) this\.putBack\(cx\)/);
  assert.match(src, /drag you or a shoal: move it \(shift: up and down\) · y: all back/, "the help line says so");
});

test("2026-11-20: the global view opens at the maintainer's view, framed as asked; a turn by key keeps the zoom", () => {
  const DEG = Math.PI / 180, near = (a, b) => Math.abs(a - b) < 1e-12;
  // iso opens 111 degrees round and 2 higher in the global view; the bowl and the tilt preset keep their opening views
  const c = D.camera("iso", 0, { x: 0, y: 0 }, true), p = D.CAMERAS.iso;
  assert.ok(near(c.yaw, p.yaw + 111 * DEG) && near(c.pitch, p.pitch + 2 * DEG) && near(c.spin, p.yaw), "the opening turn is an orbit");
  assert.ok(near(D.camera("iso").yaw, p.yaw) && near(D.camera("tilt", 0, null, true).yaw, D.CAMERAS.tilt.yaw), "only the global iso view turns");
  assert.ok(D.bowlTurn(D.camera("iso")) === D.BOWL_HOME_TURN, "the bowl's opening view is its own");
  assert.ok(c.pitch > D.PITCH_RANGE[0] && c.pitch < D.PITCH_RANGE[1], "room to orbit on either way");
  // one arrow up from the opening view raises it by a step, as from any view
  assert.ok(near(D.camera("iso", 0, D.orbitBy("iso", { x: 0, y: 0 }, 0, D.ORBIT_STEP, false), true).pitch, c.pitch + D.ORBIT_STEP));
  // framed: a fit zoomed out about the canvas's middle, then moved a little up and to the left
  const fr = D.GLOBAL_FRAME.iso;
  assert.ok(fr.zoom > 0.5 && fr.zoom < 0.7 && fr.dx < 0 && fr.dx > -0.1 && fr.dy < 0 && fr.dy > -0.05 && !D.GLOBAL_FRAME.tilt);
  // the mod: a turn by key re-projects at the zoom and pan it has, and leaves auto-fit off; a fit frames the global view
  const src = readFileSync(join(MOD, "main.js"), "utf8");
  assert.match(src, /this\.yawTurn \+= k === "," \? -YAW_STEP : YAW_STEP; this\.turned\(cx\);/, ", and . turn without a refit");
  assert.match(src, /this\.orbit = orbitBy\(this\.depth, this\.orbit, dx, dy, !this\.vm\?\.global\);\n      this\.turned\(cx\);/, "the arrows turn without a refit");
  const turned = src.slice(src.indexOf("  turned(cx) {"), src.indexOf("  /** `f`: a fresh full layout"));
  assert.ok(turned.includes("this.autoFit = false;") && !turned.includes("this.fit("), "a turn never refits");
  assert.match(src, /camera\(this\.depthNow, this\.yawTurn, this\.orbit, !!this\.vm\?\.global\)/, "the global view's camera has its opening turn");
  assert.match(src, /const fr = this\.vm\.global && GLOBAL_FRAME\[this\.depthNow\];/, "a fit frames the global view");
});

// 2026-11-18: the bowl's lip shade grew in and out with a jump. Measured over a sweep of the bowl's tilt and turn, a
// degree at a time: at about 13 degrees off the axis the cut dropped from 29 degrees past the equator to a hemisphere
// (its lean clamped at nothing, h set to 0), and the share of the inside in the shade fell from 0.505 to 0.237 between
// two neighboring degrees (tilt 0, turn -13 to -12), back up at +13; and the shade was one path under one linear
// gradient across its bounds, so most of its edge was a step of 20 to 40 percent alpha (40 of 255 levels between two
// points 2 px apart on a host's lune). These hold the shade continuous in the camera and soft at its edge.
const bowlSweep = (fn) => {
  const DEG = Math.PI / 180;
  for (const tilt of [-30, -14, 0, 8, 30, 64]) {
    let prev = null;
    for (let turn = -78; turn <= 78; turn++) {
      if (!D.bowlInView(tilt * DEG, turn * DEG)) { prev = null; continue; }
      prev = fn(SP.bowlFrame(tilt * DEG, SP.BOWL_DIST, turn * DEG), `tilt ${tilt} turn ${turn}`, prev) ?? null;
    }
  }
};
// the share of the inside (seen well inside the rim) in the shade's geometric extent, and its mean darkness as drawn
const shadeOver = (fr, N = 36) => {
  let n = 0, inside = 0, dark = 0;
  for (let i = 0; i < N; i++) for (let j = 0; j < N; j++) {
    const x = fr.rim.cx + fr.rim.w * ((2 * i) / (N - 1) - 1), y = fr.rim.cy + fr.rim.h * ((2 * j) / (N - 1) - 1);
    if (SP.rimNorm(fr, { x, y }) > 0.97) continue;
    const u = SP.bowlSurfaceAt(fr, x, y);
    if (!u) continue;
    n++;
    if (SP.rimShadeRho(fr, u) <= 1) inside++;
    dark += 1 - SP.rimShadeAt(fr, u).reduce((t, l) => t * (1 - l.alpha), 1);
  }
  return { share: inside / n, dark: dark / n };
};

test("2026-11-18: the bowl's cut and its lip shade change continuously as the camera orbits: no angle switches the shade on", () => {
  let worstShare = 0, worstDark = 0, worstH = 0, seen = 0;
  bowlSweep((fr, at, prev) => {
    const m = shadeOver(fr), h = fr.cut.h, on = SP.rimShadeLayers(fr, 0, 0, 1).length > 0;
    // the cut: seen near its axis, square to it with the rim BOWL_FAR_EXTRA past the equator, as a leaning cut leaves it
    if (Math.acos(-fr.pole.z) < 10 * Math.PI / 180) assert.ok(Math.abs(h - Math.sin(SP.BOWL_FAR_EXTRA)) < 1e-9, `${at}: the far wall kept up (h ${h.toFixed(3)})`);
    if (prev) {
      worstShare = Math.max(worstShare, Math.abs(m.share - prev.m.share));
      worstDark = Math.max(worstDark, Math.abs(m.dark - prev.m.dark));
      worstH = Math.max(worstH, Math.abs(h - prev.h));
      // where it first shows, it grows in from nothing
      if (on && !prev.on) assert.ok(m.share < 0.01, `${at}: the shade grows in from nothing (${m.share.toFixed(3)})`);
    }
    if (m.share > 0.2) seen++;
    return { m, h, on };
  });
  assert.ok(seen > 100, "the sweep sees the shade large");
  assert.ok(worstShare < 0.02, `a degree's orbit moves the shade's share of the inside by under 2 percent (${worstShare.toFixed(4)}; 0.27 before)`);
  assert.ok(worstDark < 0.01, `and its mean darkness by under 1 percent (${worstDark.toFixed(4)})`);
  assert.ok(worstH < 0.02, `and the cut's height by under 0.02 (${worstH.toFixed(4)}; 0.485 before)`);
});

test("2026-11-18: the lip's shade is soft: fine layers from dark under the rim to nothing at its edge, no step", () => {
  const tone = SP.rimShadeTone(), rgb = SP.rgb8;
  // darkest under the rim, BOWL.shade there; nothing at or past the geometric shadow's edge (rho 1)
  assert.ok(tone.length >= 12 && tone.length <= SP.BOWL_SHADE_LAYERS, `${tone.length} layers`);
  assert.ok(tone.every((l, i) => l.s <= 1 && (i === 0 || l.s < tone[i - 1].s)), "nested, all inside the geometric edge");
  const full = 1 - tone.reduce((t, l) => t * (1 - Math.round(l.alpha * 255) / 255), 1);
  assert.ok(Math.abs(full - SP.BOWL.shade) < 0.06, `as dark as BOWL.shade under the rim (${full.toFixed(3)})`);
  assert.ok(tone.every((l) => l.alpha <= 12 / 255), "each layer a few of 255");
  const DEG = Math.PI / 180;
  let worst = 0, worstLayer = 0, layerSteps = 0, fine = 0;
  for (const [tilt, turn] of [[-14, -70], [-14, -40], [-14, -14], [0, 0], [-14, 30], [30, 40], [64, 0], [-30, 60]]) {
    const fr = SP.bowlFrame(tilt * DEG, SP.BOWL_DIST, turn * DEG), layers = SP.rimShadeLayers(fr, 0, 0, 1);
    // drawn as the sampler sees it: each layer's far edge where rho is that layer's reach (or held just inside the rim,
    // where the near wall hides the wall it would fall on), in a handful of path commands
    layers.forEach((l, k) => {
      assert.ok(l.cmds.length <= 10, `tilt ${tilt} turn ${turn}: a layer in ${l.cmds.length} commands`);
      const cs = l.cmds.filter((c) => c[0] === "C"), back = cs.slice(cs.length - Math.ceil(cs.length / 2), -1);
      for (const c of back) {
        const p = { x: c[5], y: c[6] };
        if (SP.rimNorm(fr, p) > 0.99) continue;
        const rho = SP.rimShadeRho(fr, SP.bowlSurfaceAt(fr, p.x, p.y));
        assert.ok(Math.abs(rho - l.s) < 0.03, `tilt ${tilt} turn ${turn} layer ${k}: its edge at rho ${rho.toFixed(3)}, not ${l.s.toFixed(3)}`);
      }
    });
    // across the inside, along lines every way (300 points across the rim, about 2 px apart), over the bare wall and
    // hosts' washes, under as many depth caps: one layer's edge steps the color by three of 255 or less (four, with the
    // wall's own light changing between the two points), and no two neighbors differ by more than eight (a thin shade by
    // the rim falls off within a few px; 40 before)
    for (const tint of [null, M.HOST_COLORS[0], M.HOST_COLORS[1]]) for (const ang of [0, 0.7, 1.4, 2.1, 2.8]) {
      let prev = null;
      for (let i = -150; i <= 150; i++) {
        const p = { x: fr.rim.cx + (i / 150) * fr.rim.w * Math.cos(ang), y: fr.rim.cy + (i / 150) * fr.rim.h * Math.sin(ang) };
        if (SP.rimNorm(fr, p) > 0.97) { prev = null; continue; }
        const u = SP.bowlSurfaceAt(fr, p.x, p.y), c = rgb(SP.bowlColorAt(fr, p.x, p.y, tint));
        const cur = { c, deep: SP.bowlDepthAt(fr, u), n: SP.rimShadeAt(fr, u).length };
        if (prev && prev.deep === cur.deep) {
          const step = Math.max(...c.map((v, j) => Math.abs(v - prev.c[j])));
          worst = Math.max(worst, step);
          if (Math.abs(prev.n - cur.n) === 1) { worstLayer = Math.max(worstLayer, step); layerSteps++; if (step <= 3) fine++; }
        }
        prev = cur;
      }
    }
  }
  assert.ok(worstLayer <= 4 && fine >= 0.97 * layerSteps && layerSteps > 500, `a layer's edge steps by at most 4 of 255 (${worstLayer}), nearly always 3 (${fine} of ${layerSteps})`);
  assert.ok(worst <= 8, `no step over 8 of 255 anywhere in the shade (${worst})`);
});

test("2026-11-18: the bowl draws its soft shade in budget, every layer in the lite scene too", () => {
  const DEG = Math.PI / 180, la = L.layoutGraph(alpha);
  for (const [ox, oy] of [[0, 0], [40, 0], [70, 14], [120, 0], [148, 60], [-8, -16]]) {
    const pa = D.projectLayout(alpha, la, D.camera("iso", 0, D.orbitBy("iso", null, ox * DEG, oy * DEG, true)));
    for (const lite of [false, true]) {
      const sc = S.buildScene(alpha, pa, { width: 1400, height: 860, tf: G.identity(), motion: "full", lite });
      const shade = sc.items.filter((it) => it.id.startsWith("bowl-shade-"));
      assert.equal(shade.length, SP.rimShadeLayers(pa.bowl.frame, 0, 0, 1).length, `${ox},${oy}: every layer drawn${lite ? ", lite too" : ""}`);
      assert.ok(cmdCount(shade) <= 10 * SP.BOWL_SHADE_LAYERS, `${ox},${oy}: the shade in ${cmdCount(shade)} commands`);
      const bowl = sc.items.filter((it) => it.t === "path" && it.id.startsWith("bowl-") && !it.id.startsWith("bowl-shadow-"));
      assert.ok(cmdCount(bowl) <= 500, `${ox},${oy}: the bowl in ${cmdCount(bowl)} commands`);
      assert.ok(cmdCount(sc.items.filter((it) => it.t === "path")) <= BUDGET.shoal, `${ox},${oy}: the scene in budget`);
    }
  }
});

test("2026-11-18: you are magenta, the needs-you color, in every view, and stand apart from the globes, the hosts and the bowl", () => {
  // with nothing open too (you were the ink grey then: a grey glass ball in the grey glass bowl)
  const calm = structuredClone(doc);
  for (const n of calm.nodes) if (n.kind === "user") n.work = { ...(n.work ?? {}), asks_open: 0, grants_pending: 0 };
  for (const vm of [M.buildModel(calm, "global"), M.buildModel(calm, A), global, alpha]) {
    assert.equal(vm.nodes.find((n) => n.kind === "user").visual.color, M.PALETTE.magenta, `${vm.view}: you are magenta`);
  }
  // clearly apart from every host's color and every shoal's pastel (the nearest, the rose host, is 33 apart in Lab; a
  // green you would be 22 from the mint pastel and 25 from the green host)
  for (const c of [...M.HOST_COLORS, ...M.PASTELS]) assert.ok(deltaE(M.PALETTE.magenta, c) > 30, `apart from ${c}`);
  // in the bowl the glass ball's body is your color: its middle, as drawn over the wall behind you, far from that wall
  for (const cam of [D.camera("iso"), D.camera("tilt", 0, D.orbitBy("tilt", null, 0.7, 0.3, true))]) {
    const pa = D.projectLayout(alpha, L.layoutGraph(alpha), cam), fr = pa.bowl.frame;
    const sc = S.buildScene(alpha, pa, { width: 1000, height: 700, tf: G.identity(), motion: "off" });
    const user = alpha.nodes.find((n) => n.kind === "user"), body = sc.items.find((it) => it.id === `you-glass-body-${user.id}`);
    const p = pa.pos.get(user.id), nx = p.x / pa.bowl.R, ny = p.y / pa.bowl.R, b = S.bowlHostAt(fr, pa.bands, nx, ny);
    const wall = SP.bowlColorAt(fr, nx, ny, b?.color ?? null);
    const mid = SP.over(wall, G.withAlpha(G.mix(body.bg.from.slice(0, 7), body.bg.to.slice(0, 7), 0.5), (alphaOf(body.bg.from) + alphaOf(body.bg.to)) / 2));
    assert.ok(deltaE(mid, wall) > 30, `${cam.name}: the ball (${mid}) reads apart from the wall behind it (${wall}): ${deltaE(mid, wall).toFixed(0)}`);
    const [, a0, b0] = labOf(mid);
    assert.ok(Math.hypot(a0, b0) > 30 && a0 > 20, `${cam.name}: a saturated magenta (${mid}: chroma ${Math.hypot(a0, b0).toFixed(0)})`);
  }
});

// 2026-12-07 (maintainer: "a buffer/margin between the dividing line between the server surfaces"): a role's margin from
// the line between two hosts was a fifth of its lune's AZIMUTH, and the lines meet at the bowl's bottom, so a role near the
// bottom passed it lying on the line: 13 to 42 percent of the places below had a role's disc over a line, the opening view
// of every two-host shoal among them.
test("2026-12-07: in the bowl every role's edge is clear of the lines between the hosts, on the surface and as drawn, at every orbit", () => {
  const DEG = Math.PI / 180;
  // the fixture's roles as templates, their CI job hosts dropped (a host that only runs jobs gets a lune of its own)
  const tmpl = doc.nodes.filter((n) => n.kind === "role" && n.shoal === A).map((n) => {
    const { job_host: _h, job: _j, ...state } = n.state ?? {};
    return { ...n, state };
  });
  const shoalWith = (counts) => {
    const d = structuredClone(doc);
    d.nodes = d.nodes.filter((n) => !(n.kind === "role" && n.shoal === A));
    d.hosts = counts.map((_, h) => ({ id: `host:host-${h}`, name: `host-${h}`, home: h === 0 }));
    let k = 0;
    counts.forEach((c, h) => { for (let j = 0; j < c; j++, k++) d.nodes.push({ ...structuredClone(tmpl[k % tmpl.length]), id: `${A}:r${h}-${j}`, slug: `r${h}-${j}`, label: `r${h}-${j}`, host: `host-${h}` }); });
    const ids = new Set(d.nodes.map((n) => n.id));
    d.edges = d.edges.filter((e) => ids.has(e.src) && ids.has(e.dst));
    return d;
  };
  // how far a point is from a line between two hosts as it is drawn (its part in view, finely sampled)
  const lineOf = (fr, phi) => { const top = SP.seenTheta(fr, phi); return Array.from({ length: 61 }, (_, i) => SP.bowlProject(fr, SP.bowlPoint(fr, (top * i) / 60, phi))); };
  const gapTo = (l, p) => Math.min(...l.slice(1).map((b, i) => {
    const a = l[i], dx = b.x - a.x, dy = b.y - a.y, t = Math.max(0, Math.min(1, ((p.x - a.x) * dx + (p.y - a.y) * dy) / (dx * dx + dy * dy || 1)));
    return Math.hypot(a.x + t * dx - p.x, a.y + t * dy - p.y);
  }));
  // the surface's own measure, against a straight search along the meridian
  for (const [th, phi, a] of [[0.3, 1, 0.2], [1.4, 2, 1.9], [0.8, 0, 2.5], [0.05, 3, 1.5]]) {
    const v = (t, p) => [Math.sin(t) * Math.cos(p), Math.sin(t) * Math.sin(p), Math.cos(t)], q = v(th, phi);
    const least = Math.min(...Array.from({ length: 4001 }, (_, i) => { const w = v((i * Math.PI) / 4000, a); return Math.acos(Math.min(1, w[0] * q[0] + w[1] * q[1] + w[2] * q[2])); }));
    assert.ok(Math.abs(D.meridianGap(th, phi, a) - least) < 2e-3, `the distance to a meridian: ${D.meridianGap(th, phi, a)} and ${least}`);
  }
  assert.ok(D.LUNE_MARGIN >= 0.05 && D.ROLE_SMALLEST >= 0.7);
  const gaps = [], aparts = [];
  let moved = [];
  for (const counts of [[1], [5], [1, 1], [2, 1], [6, 1], [3, 3], [1, 6], [1, 1, 1], [4, 2, 1], [2, 2, 2], [5, 1, 1], [1, 6, 2]]) {
    const vm = M.buildModel(shoalWith(counts), A), la = L.layoutGraph(vm), user = vm.nodes.find((n) => n.kind === "user");
    // the opening view, each limit of the orbit and its corners, between them, and the bowl spun round its axis
    for (const [ox, oy] of [[0, 0], [-8, 0], [-8, 24], [-8, -16], [40, 0], [80, 40], [120, 0], [0, 60], [-40, -30], [148, 0], [148, 78], [-8, 78]]) for (const yaw of [0, 1.1, 2.2, 3.3, 4.4, 5.5]) {
      const pa = D.projectLayout(vm, la, D.camera("iso", yaw, D.orbitBy("iso", null, ox * DEG, oy * DEG, true))), fr = pa.bowl.frame, Rs = pa.bowl.R;
      assert.equal(pa.bands.length, counts.length);
      const where = `${counts} ${ox},${oy} yaw ${yaw}`, lines = counts.length > 1 ? pa.bands.map((b) => lineOf(fr, b.a0)) : [];
      const discs = [...pa.surfaceOf].map(([id, s]) => { const p = pa.pos.get(id); return { id, s, x: p.x / Rs, y: p.y / Rs, r: (vm.byId.get(id).visual.r * pa.scaleOf.get(id)) / Rs, rw: pa.casts.find((c) => c.id === `r-${id}`).r0 / Rs }; });
      const yp = pa.pos.get(user.id), you = { x: yp.x / Rs, y: yp.y / Rs, r: (user.visual.r * pa.scaleOf.get(user.id)) / Rs };
      discs.forEach((d, i) => {
        assert.equal(d.s.host, vm.byId.get(d.id).host, `${d.id}: on its own host's lune`);
        // in view, behind you, clear of you and of every other role
        assert.ok(SP.rimNorm(fr, d) <= D.BOWL_VIEW + 0.03 && SP.bowlPoint(fr, d.s.theta, d.s.phi).z <= D.bowlNearest(fr) + 5e-3, `${where}: ${d.id} in view`);
        assert.ok(Math.hypot(d.x - you.x, d.y - you.y) - d.r - you.r > 0.03, `${where}: ${d.id} clear of you`);
        for (const e of discs.slice(i + 1)) aparts.push(Math.hypot(d.x - e.x, d.y - e.y) - d.r - e.r);
        assert.ok(!aparts.length || aparts.at(-1) > 0.02, `${where}: ${d.id} apart from the others`);
        if (!lines.length) return;
        assert.equal(S.bowlHostAt(fr, pa.bands, d.x, d.y)?.host, d.s.host, `${where}: ${d.id}'s own host's lune under its middle`);
        const drawn = Math.min(...lines.map((l) => gapTo(l, d))) - d.r, surface = Math.min(...pa.bands.map((b) => D.meridianGap(d.s.theta, d.s.phi, b.a0))) - d.rw;
        assert.ok(drawn > 0.015 && surface > 0.015, `${where}: ${d.id}'s edge ${drawn.toFixed(3)} from a line as drawn, ${surface.toFixed(3)} on the surface`);
        if (!ox && !oy && !yaw) assert.ok(drawn > 0.6 * D.LUNE_MARGIN, `${where}: ${d.id} ${drawn.toFixed(3)} from a line at the opening view`);
        gaps.push(drawn);
      });
    }
    // a role keeps its place on the surface as the camera orbits, moving only to stay clear and in view
    let prev = null;
    for (let ox = -8; ox <= 148; ox += 8) {
      const pa = D.projectLayout(vm, la, D.camera("iso", 0, D.orbitBy("iso", null, ox * DEG, 0, true)));
      const now = new Map([...pa.surfaceOf].map(([id, s]) => [id, { x: Math.sin(s.theta) * Math.cos(s.phi), y: Math.sin(s.theta) * Math.sin(s.phi), z: Math.cos(s.theta) }]));
      if (prev) for (const [id, p] of now) { const q = prev.get(id); moved.push(Math.hypot(p.x - q.x, p.y - q.y, p.z - q.z)); }
      prev = now;
    }
  }
  const at = (xs, f) => xs.sort((a, b) => a - b)[Math.floor(f * (xs.length - 1))];
  assert.ok(gaps.length > 2000 && at(gaps, 0.05) > 0.75 * D.LUNE_MARGIN, `${gaps.length} places, 19 in 20 of them at least ${at(gaps, 0.05).toFixed(3)} from a line`);
  assert.ok(at(moved, 0.5) < 0.02 && at(moved, 0.9) < 0.2, `a press moves a role ${at(moved, 0.5).toFixed(3)} on the surface, one in ten over ${at(moved, 0.9).toFixed(3)}`);
});

// ---- freshness (maintainer, 2026-11-22: at startup the lattice and rail showed status not live yet, with nothing to say so)
const F = await import(join(MOD, "fresh.js"));
const T0 = Date.parse("2026-11-02T20:00:00Z");
const withFresh = (fresh, mark = {}) => {
  const d = structuredClone(doc);
  d.fresh = fresh;
  for (const n of d.nodes) if (mark[n.id]) n.state = { ...n.state, stale: mark[n.id] };
  return d;
};
const live = { as_of: "2026-11-02T20:00:00Z", age_s: 20, stale_after_s: 90, stale: false, reasons: [] };

test("fresh.js: the feed's block, judged with this clock: stale when the feed says so or past its limit; no block, no verdict", () => {
  assert.equal(F.freshness(undefined), null, "an older feed carries none: not judged");
  assert.equal(F.freshness(null), null);
  const f = F.freshness(live, T0 + 60_000);
  assert.deepEqual(f, { stale: false, old: false, ageS: 60, limit: 90, reasons: [] });
  const old = F.freshness(live, T0 + 91_000);
  assert.ok(old.stale && old.old && old.ageS === 91 && old.reasons[0] === "old", JSON.stringify(old));
  assert.equal(F.staleLine(old), "status 2 min old: not written since");
  assert.equal(F.staleLine(F.freshness(live, T0 + 3 * 3600_000)), "status 3 h old: not written since");
  const unread = F.freshness({ ...live, stale: true, reasons: ["unread"] }, T0 + 1000);
  assert.ok(unread.stale && !unread.old);
  assert.equal(F.staleLine(unread, 2), "2 roles: its host's live state is not read yet");
  assert.equal(F.staleLine(F.freshness({ ...live, stale: true, reasons: ["new-reason"] }, T0), 1), "1 role: new-reason", "an unknown reason is said as it is");
  assert.equal(F.staleLine(f), "", "live: nothing to say");
  assert.notEqual(F.freshSignature(f), F.freshSignature(old), "going stale redraws");
  assert.equal(F.freshSignature(F.freshness(live, T0 + 100_000)), F.freshSignature(F.freshness(live, T0 + 100_500)), "a poll a moment later draws nothing new");
});

test("a role marked not live is greyed, flagged on its rail row and its card; the doc's age greys every role", () => {
  const tune = `${A}:tune`, core = `${A}:core`;
  const d = withFresh({ ...live, stale: true, reasons: ["unread"] }, { [tune]: "unread" });
  const vm = M.buildModel(d, "global", { now: T0 + 1000 });
  const base = global.byId.get(tune).visual.opacity;
  assert.equal(vm.byId.get(tune).stale, "unread");
  assert.ok(Math.abs(vm.byId.get(tune).visual.opacity - base * M.STALE_OPACITY) < 1e-9, "greyed");
  assert.equal(vm.byId.get(core).stale, null, "the others stay as they are");
  assert.equal(vm.byId.get(core).visual.opacity, global.byId.get(core).visual.opacity);
  assert.equal(vm.byId.get("user").stale, null, "only roles carry a status");
  assert.equal(vm.needsYou.find((r) => r.id === tune).stale, "unread", "its needs-you row says so");
  assert.equal(vm.staleN, 1);
  assert.equal(M.staleText(vm), "1 role: its host's live state is not read yet");
  assert.ok(M.cardLines(vm, tune).rows.some(([k, v]) => k === "updating" && v === F.STALE_TEXT.unread), "its card says why");
  assert.notEqual(M.visualSignature(vm), M.visualSignature(M.buildModel(withFresh(live), "global", { now: T0 + 1000 })), "a change of freshness redraws");
  // a doc whose writer stopped: every role greys, the rail says how old
  const old = M.buildModel(withFresh(live), "global", { now: T0 + 600_000 });
  assert.ok(old.nodes.filter((x) => x.kind === "role").every((x) => x.stale === "old"));
  assert.equal(M.staleText(old), "status 10 min old: not written since");
  assert.equal(M.staleText(M.buildModel(withFresh(live), "global", { now: T0 + 1000 })), "", "live: nothing said");
  assert.equal(M.staleText(global), "", "the fixture has no block: as before");
  // drilled into a shoal, only its roles count
  assert.equal(M.buildModel(d, B, { now: T0 + 1000 }).staleN, 0);
});

test("the pulse drawer greys a stale needs-you row and says it is updating", () => {
  const tune = `${A}:tune`;
  const pm = M.pulseModel(withFresh({ ...live, stale: true, reasons: ["unread"] }, { [tune]: "unread" }), { now: T0 + 1000 });
  assert.equal(pm.needs.find((r) => r.id === tune).stale, "unread");
  assert.equal(pm.staleText, "1 role: its host's live state is not read yet");
  const pl = M.pulseModel(withFresh(live), { now: T0 + 1000 });
  assert.equal(pl.staleText, "");
  assert.notEqual(M.pulseSignature(pm), M.pulseSignature(pl), "it redraws when freshness changes");
  assert.ok(M.pulseModel(withFresh(live), { now: T0 + 600_000 }).needs.every((r) => r.stale === "old"));
});
