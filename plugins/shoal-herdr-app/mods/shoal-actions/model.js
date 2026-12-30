// model.js: the shoal actions dialog's decisions. Pure: no Herdr or GPUI imports, so it runs
// under Node (tests/herdr_app/test_shoal_actions.mjs).
//
// The dialog is a front end over one CLI contract (additive v1; unknown fields are ignored):
//   shoal ui act-plan roles --json [--shoal ID]
//     -> {"v":1,"kind":"shoal-act-roles","shoals":[{"id","tag","roles":[{"slug","host","needs_you","status"}]}]}
//   shoal ui act-plan <write verb> --shoal ID [...] --json
//     -> {"v":1,"kind":"shoal-act-plan","verb","shoal","role","command","preview","cost","confirm","token","expires_s"}
//   shoal ui act-apply --token T --json
//     -> {"v":1,"kind":"shoal-act-result","rc","command","output"}
//   shoal ui act-plan <view verb> --shoal ID [--role SLUG] --json
//     -> {"v":1,"kind":"shoal-act-view","verb","shoal","role","text", "asks"?: [...]}
//   shoal ui act-plan sessions --json   (on each machine: the sessions a standalone seat could be made of)
//     -> {"v":1,"kind":"shoal-act-view","verb":"sessions","host","sessions":[{"harness","session","label","state","cwd","job"}]}
//   errors: a non-zero exit with {"v":1,"kind":"shoal-act-error","error"} on stdout.
// Every write is the CLI's apply; this module only builds argv and reads replies.

export const MOD = "shoal-actions";
export const SIZE = { width: 640, height: 600 };

export const KINDS = {
  roles: "shoal-act-roles",
  plan: "shoal-act-plan",
  result: "shoal-act-result",
  view: "shoal-act-view",
  error: "shoal-act-error",
};

/** The `shoal.pane` label shoal puts on every card terminal: `<shoal id>/<role>`. */
export const PANE_LABEL = "shoal.pane";
const NOT_ROLES = new Set(["overview", "ledger"]);

const arr = (v) => (Array.isArray(v) ? v : []);
const obj = (v) => (v && typeof v === "object" && !Array.isArray(v) ? v : null);
const str = (v) => (typeof v === "string" ? v : v == null ? "" : String(v));
const strOrNull = (v) => (typeof v === "string" && v.trim() ? v.trim() : null);

// ---- verbs and their forms

/**
 * The dialog's verbs, in button order. kind: "write" (a form, a plan, a confirm) or "view"
 * (read-only text). role: "one" (needs a role), "any" (a role or `*`), "none" (shoal-level).
 */
export const VERBS = [
  { verb: "msg", label: "Message", kind: "write", role: "any", fields: ["text", "wake"], about: "mail a role, or every role (*)" },
  { verb: "offer", label: "Offer", kind: "write", role: "one", fields: ["item", "note"], about: "offer an item to a role" },
  { verb: "withdraw", label: "Withdraw", kind: "write", role: "none", fields: ["item"], about: "withdraw an open offer" },
  { verb: "next", label: "Next", kind: "view", role: "one", about: "a role's queue, offers and mail (marks nothing read)" },
  { verb: "queue", label: "Queue", kind: "queue", role: "one", about: "lay out this role's queue: reorder, add candidates (another role's items move by transfer), drop, mark blocked" },
  { verb: "asks", label: "Asks", kind: "view", role: "opt", about: "open asks and roles waiting on a question (one role's, when one is picked)" },
  { verb: "offline", label: "Offline", kind: "write", role: "none", scoped: true, fields: ["state", "autonomous", "until", "note"], about: "user-offline mode on or off; autonomous: grants you signed for it hold while you are away" },
  { verb: "freeze", label: "Freeze", kind: "write", role: "none", scoped: true, fields: ["state", "note", "noWake"], about: "freeze mode on or off" },
  { verb: "handoff", label: "Handoff", kind: "write", role: "one", sessionAlso: true, fields: ["ecosystem", "account", "model", "effort", "handoffDoc", "handoffNote", "prepare", "throughQuestion", "force"], about: "request a restart-ready checkpoint, then hand off from its start doc; progress continues if this dialog closes" },
  { verb: "fill", label: "Fill", kind: "write", role: "one", fields: ["fillTo", "note"], about: "where this role's work comes from: the board (self) or your offers (assigned)" },
  { verb: "dismiss", label: "Dismiss", kind: "write", role: "one", sessionAlso: true, fields: ["undo"], about: "clear this needs-you until something new is raised (a seat: until its next reply); it stays as it is" },
  { verb: "remove-role", label: "Remove", kind: "write", role: "one", fields: ["removeForce"], about: "take this role out for good: stop it, remove it from the shoal and its harness's list; the ledger keeps its history" },
  { verb: "remove-session", label: "Remove", kind: "write", role: "none", sessionOnly: true, fields: ["removeForce"], about: "take this standalone session out for good: stop it and remove it from its harness's list" },
  { verb: "add-role", label: "New role", kind: "write", role: "none", fields: ["slug", "title", "doc", "starter", "guidance", "nextSteps", "grants", "provider", "account", "model", "effort", "host", "fill"], about: "start a new session as a role of this shoal, from its start doc (or one written for it)" },
  { verb: "add-session", label: "Add session", kind: "write", role: "none", hostLevel: true, run: "Add standalone seat", fields: ["label", "pick"], about: "save a standalone session (Claude, opencode, Codex, Muse, Google) as a seat and open its space" },
  { verb: "status", label: "Status", kind: "view", role: "none", about: "every role's status, with health conditions" },
  { verb: "conditions", label: "Conditions", kind: "view", role: "none", about: "health conditions now" },
  { verb: "upgrade", label: "Upgrade preview", kind: "view", role: "none", about: "what an upgrade would roll out (applying stays a CLI step)" },
];

export const verbInfo = (verb) => VERBS.find((v) => v.verb === verb) ?? null;
export const isWrite = (verb) => verbInfo(verb)?.kind === "write";
export const isView = (verb) => verbInfo(verb)?.kind === "view";
export const isQueue = (verb) => verbInfo(verb)?.kind === "queue";

/** The verbs a target can use: a scope across shoals (`all`, `host:<name>`) takes only those that span shoals. */
/**
 * The verbs by what they are for, one labeled row each in the dialog: a flat wall of eighteen buttons read as one
 * undifferentiated list (2026-11-10). Each verb is in exactly one group; a test keeps the two lists in step.
 */
export const GROUPS = [
  { key: "talk", label: "Talk", verbs: ["msg", "asks"] },
  { key: "work", label: "Work", verbs: ["next", "queue", "offer", "withdraw", "fill"] },
  { key: "seat", label: "Seat", verbs: ["handoff", "dismiss", "add-role", "add-session", "remove-role", "remove-session"] },
  { key: "shoal", label: "Shoal", verbs: ["offline", "freeze"] },
  { key: "inspect", label: "Inspect", verbs: ["status", "conditions", "upgrade"] },
];

/** The verbs on offer for a target, by group, in each group's order: [{key, label, verbs: [VERB]}], empty groups left out. */
export function verbGroups(target) {
  const offered = new Map(verbsFor(target).map((v) => [v.verb, v]));
  return GROUPS.map((g) => ({ key: g.key, label: g.label, verbs: g.verbs.map((k) => offered.get(k)).filter(Boolean) }))
    .filter((g) => g.verbs.length);
}

export function verbsFor(target) {
  if (strOrNull(target?.session)) return VERBS.filter((v) => v.sessionOnly || v.sessionAlso);
  return VERBS.filter((v) => !v.sessionOnly && (v.hostLevel || !strOrNull(target?.scope) || v.scoped));
}

/** "every shoal" or "shoals on <host>", for the dialog's header. */
export function scopeLabel(scope) {
  const s = str(scope);
  return s === "all" ? "every shoal" : s.startsWith("host:") ? `shoals on ${s.slice(5)}` : "";
}

/** Field definitions. kind: "text" (an input), "toggle" (a switch), "choice" (on/off chips). */
export const FIELDS = {
  text: { key: "text", kind: "text", label: "Message", placeholder: "what to tell the role", required: true },
  wake: { key: "wake", kind: "toggle", label: "Wake it now", hint: "otherwise the mail is read at its next boundary" },
  item: { key: "item", kind: "text", label: "Item", placeholder: "repo#n:fix or repo#n:review", required: true },
  note: { key: "note", kind: "text", label: "Note", placeholder: "optional" },
  state: { key: "state", kind: "choice", label: "Mode", options: ["on", "off"], required: true },
  autonomous: { key: "autonomous", kind: "toggle", label: "Autonomous", hint: "you look in now and then; the shoal decides what your grants signed for this mode cover. Off: it keeps those decisions for you" },
  until: { key: "until", kind: "text", label: "Back at", placeholder: "ISO time with offset; empty for no time" },
  noWake: { key: "noWake", kind: "toggle", label: "Record without waking every role (--no-wake)", hint: "off: every role wakes once to see the change (tokens)" },
  ecosystem: { key: "ecosystem", kind: "choice", label: "Provider (leave unpicked to keep the current one)", options: ["claude", "codex", "opencode", "muse", "google"] },
  // shown only when the provider has two or more accounts on this host (accountOptions); its options come from there
  account: { key: "account", kind: "choice", label: "Account (unpicked: the current one on the same provider, else the provider's default)", options: [] },
  model: { key: "model", kind: "text", label: "Model", placeholder: "empty: kept on the same provider; on another, this host's default for it" },
  effort: { key: "effort", kind: "text", label: "Effort", placeholder: "empty: kept on the same provider; on another, this host's default for it" },
  undo: { key: "undo", kind: "toggle", label: "Bring it back", hint: "show it as needing you again, if it still does" },
  dryRun: { key: "dryRun", kind: "toggle", label: "Preview first (dry run)", hint: "shows what it would do and waits for a confirm; off runs it at once" },
  force: { key: "force", kind: "toggle", label: "Even if it has not said it is restart-ready", hint: "can cut off work in progress" },
  prepare: { key: "prepare", kind: "toggle", label: "Request a restart-ready checkpoint first", hint: "off: use an existing valid checkpoint; a standalone source must already be idle" },
  handoffDoc: { key: "doc", kind: "text", label: "Start doc", placeholder: "empty: the seat's saved start doc",
    hint: "empty: its saved start doc (plan_state.md) is used" },
  handoffNote: { key: "note", kind: "text", label: "Restart note", placeholder: "anything the new session should know first",
    hint: "added to the new session's first prompt, after its start doc; this handoff only" },
  throughQuestion: { key: "throughQuestion", kind: "toggle", label: "Through an open question",
    hint: "a seat stopped at a question: stop that turn and resume it with the checkpoint request (the question is dropped)" },
  slug: { key: "slug", kind: "text", label: "Role name", placeholder: "its slug: a-z, 0-9 and -", required: true },
  title: { key: "title", kind: "text", label: "Title", placeholder: "what the role is for", required: true },
  doc: { key: "doc", kind: "text", label: "Start doc", placeholder: "its plan_state.md on the shoal's home host (## Mission, ## Current state, grants-needed)", required: true },
  fillTo: { key: "fill", kind: "choice", label: "Its work comes from", options: ["self", "assigned"], required: true },
  starter: { key: "starter", kind: "toggle", label: "Write a starter doc from guidance", hint: "a plan_state.md at the path above, from what you type below; never over an existing file" },
  guidance: { key: "guidance", kind: "text", label: "Guidance (its mission)", placeholder: "what the role is for and delivers, in a sentence or two", required: true },
  nextSteps: { key: "nextSteps", kind: "text", label: "First steps", placeholder: "separated by ; (the doc adds taking work and keeping it current)" },
  grants: { key: "grants", kind: "text", label: "Grants it needs", placeholder: "scope and giver, separated by ; (empty: none pending)" },
  provider: { key: "ecosystem", kind: "choice", label: "Provider", options: ["claude", "codex", "opencode", "muse", "google"], required: true },
  host: { key: "host", kind: "text", label: "Host", placeholder: "empty: the shoal's home; else a [hosts.*] route name" },
  fill: { key: "fill", kind: "choice", label: "Work comes from (unpicked: the board, self)", options: ["self", "assigned"] },
  pick: { key: "pick", kind: "sessions", label: "Session (every machine's, roles left out)", required: true },
  label: { key: "label", kind: "text", label: "Seat name (filters the list as you type)", placeholder: "type to filter, or pick a session below", required: true },
  removeForce: { key: "force", kind: "toggle", label: "Even if it is running or holds an active item", hint: "stops it first and can cut off work in progress" },
};

/** The next local `hour`:00 with its UTC offset (2026-11-04T09:00-07:00): the usual offline end. */
export function nextMorning(now = new Date(), hour = 9) {
  const t = new Date(now.getTime());
  t.setHours(hour, 0, 0, 0);
  if (t.getTime() <= now.getTime()) t.setDate(t.getDate() + 1);
  const pad = (n) => String(n).padStart(2, "0");
  const off = -t.getTimezoneOffset();
  const sign = off >= 0 ? "+" : "-";
  const a = Math.abs(off);
  return `${t.getFullYear()}-${pad(t.getMonth() + 1)}-${pad(t.getDate())}T${pad(t.getHours())}:${pad(t.getMinutes())}${sign}${pad(Math.floor(a / 60))}:${pad(a % 60)}`;
}

/** The verbs that preview unless told not to: permanent, able to cut off work, or waking every role. */
export const PREVIEW_FIRST = new Set(["freeze", "handoff", "remove-role", "remove-session", "add-role"]);

const WEEKDAYS = ["Sun", "Mon", "Tue", "Wed", "Thu", "Fri", "Sat"];
const MONTHS = ["Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"];

/** An offline note's default, from its `until`: "Back Wed Nov 4 09:00". Empty for no time. */
export function backNote(until) {
  const u = str(until).trim();
  if (!u) return "";
  const d = new Date(u);
  if (Number.isNaN(d.getTime())) return `Back ${u}`;
  const pad = (n) => String(n).padStart(2, "0");
  return `Back ${WEEKDAYS[d.getDay()]} ${MONTHS[d.getMonth()]} ${d.getDate()} ${pad(d.getHours())}:${pad(d.getMinutes())}`;
}

/** True when the form would run across shoals with no preview: that takes the button, naming its reach, and not Enter. */
export const runsAcross = (target, form) => Boolean(strOrNull(target?.scope)) && form?.values?.dryRun !== true
  && !verbInfo(form?.verb)?.hostLevel; // a host's verb (Add session) runs once, on its session's machine, whatever the scope

/** The form's go button when it runs at once. */
export const runLabel = (target, verb = null) => (verbInfo(verb)?.hostLevel ? verbInfo(verb).run ?? "Run"
  : strOrNull(target?.scope) ? `Run on ${scopeLabel(target.scope)}` : "Run");

/** The last `n` lines of an apply's output so far, for a screen that has room for those. */
export function lastLines(text, n = 18) {
  return str(text).replace(/\n$/, "").split("\n").slice(-n).join("\n");
}

/** A fresh form for a write verb, with its defaults (wake off, freeze records without a wake). */
export function newForm(verb, now = new Date(), prefill = {}) {
  const info = verbInfo(verb);
  if (!info || info.kind !== "write") return null;
  const values = { text: "", wake: false, item: "", note: "", state: null, autonomous: false, until: "", noWake: true, ecosystem: null, account: null, model: "", effort: "", force: false, pick: null, label: "", slug: "", title: "", doc: "", host: "", fill: null, starter: false, guidance: "", nextSteps: "", grants: "" };
  values.dryRun = PREVIEW_FIRST.has(verb);
  if (verb === "handoff") {
    values.prepare = true;
    values.standalone = false;
    values.throughQuestion = false;
  }
  values.undo = false;
  if (verb === "offline") values.until = nextMorning(now);
  for (const [k, v] of Object.entries(obj(prefill) ?? {})) if (k in values) values[k] = v;
  if (verb === "offline" && values.state === "on" && !str(values.note).trim()) values.note = backNote(values.until);
  return { verb, values };
}

/** What the Handoff form says about the start doc: the role's saved one by path when known, else the seat's saved one. */
export function handoffDocNote(form, roleDoc = null) {
  if (form?.verb !== "handoff") return null;
  if (form.values.standalone) {
    return str(form.values.doc).trim() ? `Resumes from ${str(form.values.doc).trim()}.` : "Resumes from the seat's saved start doc (its plan_state.md) unless you name another below.";
  }
  return roleDoc ? `Resumes from its start doc: ${roleDoc}` : "Resumes from its saved start doc (its plan_state.md).";
}

/** How long a handoff takes, so the dialog can be closed instead of watched (measured 2026-11-14: a standalone seat's
 * new session starts about 2 s after Apply; a role's restart records its spec in about 40 s and proves its watcher
 * within about a minute). The card follows on the next graph write (every 5 s) and the view's poll (4 s). */
export function handoffLatencyNote(form) {
  if (form?.verb !== "handoff") return null;
  const card = "its card shows in the lattice within about 10 s after";
  if (form.values.standalone) {
    return `Expect a few seconds: the new session starts about 2 s after Apply, and ${card}.${form.values.prepare ? " A checkpoint first waits for the seat's current turn and its checkpoint before that." : ""} You need not keep this open.`;
  }
  return `Expect about a minute: the restart records the new session in about 40 s and proves its watcher within a minute, and ${card}.${form.values.prepare ? " A checkpoint first waits for the role's current turn and its checkpoint before that, up to the deadline." : ""} Closing this does not cancel it.`;
}

/** The fields a form shows now: `until` and `autonomous` only while offline is being turned on. */
export function visibleFields(form) {
  if (!form) return [];
  const info = verbInfo(form.verb);
  const starterOnly = new Set(["guidance", "nextSteps", "grants"]);
  return [...arr(info?.fields).filter((k) => ((k !== "until" && k !== "autonomous") || form.values.state === "on") && (!starterOnly.has(k) || form.values.starter)
    && (k !== "handoffDoc" || form.values.standalone)
    && (k !== "throughQuestion" || (form.values.standalone && form.values.prepare))
    && (k !== "force" || (!form.values.prepare && !form.values.standalone))), "dryRun"]
    .map((k) => FIELDS[k]);
}

/** The text inputs of a form in Tab order (keys). */
export const textFields = (form) => visibleFields(form).filter((f) => f.kind === "text").map((f) => f.key);

/** Tab and Shift-Tab between a form's text inputs, wrapping. `at`: the focused key or null. */
export function nextField(form, at, back = false) {
  const keys = textFields(form);
  if (!keys.length) return null;
  const i = keys.indexOf(at);
  if (i < 0) return back ? keys[keys.length - 1] : keys[0];
  return keys[(i + (back ? keys.length - 1 : 1)) % keys.length];
}

/** Sets one value; returns a new form. */
export function setValue(form, key, value) {
  if (!form) return form;
  const values = { ...form.values, [key]: value };
  if (key === "ecosystem" && value !== form.values.ecosystem) Object.assign(values, { account: null, accountSuggested: false }); // an account is one provider's
  if (form.verb === "offline") {
    // the note follows the back time until someone writes their own; coming back, a default says nothing
    const was = backNote(form.values.until);
    const untouched = !str(form.values.note).trim() || form.values.note === was;
    if (key === "state" && value === "on" && untouched) values.note = backNote(values.until);
    if (key === "state" && value !== "on" && form.values.note === was) values.note = "";
    if (key === "until" && form.values.state === "on" && untouched) values.note = backNote(value);
  }
  return { ...form, values };
}

/** The role a verb would act on, given the picked role (`*` only where the verb allows it). */
export function roleFor(verb, role) {
  const info = verbInfo(verb);
  if (!info || info.role === "none") return null;
  if (info.role === "opt") return role === "*" ? null : strOrNull(role); // a role narrows it; none is all of them
  if (role === "*" && info.role !== "any") return null;
  return strOrNull(role);
}

/** Why a verb cannot run yet for this target and form, or null when it can. */
export function validate(verb, target, form = null) {
  const info = verbInfo(verb);
  if (!info) return `unknown action ${verb}`;
  if (info.sessionOnly || (info.sessionAlso && strOrNull(target?.session))) {
    if (!strOrNull(target?.session)) return "no session named";
  } else if (info.hostLevel) {
    // a seat is a host's, not a shoal's: nothing to pick above the form
  } else if (strOrNull(target?.scope)) {
    if (!info.scoped) return `${info.label} works on one shoal: pick one`;
  } else if (!strOrNull(target?.shoal)) return "pick a shoal first";
  if (!strOrNull(target?.session) && info.role !== "none" && info.role !== "opt" && !roleFor(verb, target?.role)) {
    return info.role === "any" ? "pick a role (or * for everyone)" : "pick a role first (not *)";
  }
  if (info.kind !== "write") return null;
  if (!form || form.verb !== verb) return "the form is missing";
  for (const f of visibleFields(form)) {
    if (!f.required) continue;
    const v = form.values[f.key];
    if (f.kind === "choice" && !f.options.includes(v)) return `pick ${f.options.join(" or ")}`;
    if (f.kind === "sessions" && !obj(v)) return "pick a session";
    if (f.kind === "text" && !str(v).trim()) return f.key === "text" ? "type a message" : `type the ${f.label.toLowerCase()}`;
  }
  return null;
}

/** argv for the roles list (run as `exec("shoal", argv, {on})`). */
export function rolesArgv(shoal = null) {
  return ["ui", "act-plan", "roles", "--json", ...(strOrNull(shoal) ? ["--shoal", shoal] : [])];
}

/**
 * argv for a verb's plan or view. Free text goes as `--opt=value`, so a value that starts with a
 * dash is never read as an option. Throws when validate() would refuse.
 */
export function planArgv(verb, target, form = null) {
  const why = validate(verb, target, form);
  if (why) throw new Error(why);
  const info = verbInfo(verb);
  const argv = ["ui", "act-plan", verb, ...(info.hostLevel ? [] : strOrNull(target.session) ? [`--session=${target.session}`]
    : strOrNull(target.scope) ? ["--scope", target.scope] : ["--shoal", target.shoal])];
  const role = roleFor(verb, target.role);
  if (role) argv.push(`--role=${role}`);
  if (isWrite(verb)) {
    const v = form.values;
    const text = (k) => str(v[k]).trim();
    if (!v.dryRun) argv.push("--no-preview");
    if (verb === "msg") {
      argv.push(`--text=${str(v.text).trim()}`);
      if (v.wake) argv.push("--wake");
    } else if (verb === "offer") {
      argv.push(`--item=${text("item")}`);
      if (text("note")) argv.push(`--note=${text("note")}`);
    } else if (verb === "withdraw") {
      argv.push(`--item=${text("item")}`);
    } else if (verb === "offline") {
      argv.push("--state", v.state);
      if (v.state === "on" && v.autonomous) argv.push("--autonomous");
      if (v.state === "on" && text("until")) argv.push(`--until=${text("until")}`);
      if (text("note")) argv.push(`--note=${text("note")}`);
    } else if (verb === "freeze") {
      argv.push("--state", v.state);
      if (text("note")) argv.push(`--note=${text("note")}`);
      if (v.noWake) argv.push("--no-wake");
    } else if (verb === "handoff") {
      if (strOrNull(v.ecosystem)) argv.push(`--ecosystem=${v.ecosystem}`);
      if (strOrNull(v.account)) argv.push(`--account=${v.account}`);
      if (text("model")) argv.push(`--model=${text("model")}`);
      if (text("effort")) argv.push(`--effort=${text("effort")}`);
      if (target.session && text("doc")) argv.push(`--doc=${text("doc")}`);
      if (text("note")) argv.push(`--note=${text("note")}`);
      if (!v.prepare) argv.push("--no-prepare");
      if (target.session && v.prepare && v.throughQuestion) argv.push("--through-question");
      if (!target.session && !v.prepare && v.force) argv.push("--force");
    } else if (verb === "dismiss" && v.undo) {
      argv.push("--undo");
    } else if ((verb === "remove-role" || verb === "remove-session") && v.force) {
      argv.push("--force");
    } else if (verb === "fill") {
      argv.push(`--fill=${v.fill}`);
      if (text("note")) argv.push(`--note=${text("note")}`);
    } else if (verb === "add-role") {
      argv.push(`--slug=${text("slug")}`, `--title=${text("title")}`, `--doc=${text("doc")}`, `--ecosystem=${v.ecosystem}`);
      for (const k of ["model", "effort", "host"]) if (text(k)) argv.push(`--${k}=${text(k)}`);
      if (strOrNull(v.account)) argv.push(`--account=${v.account}`);
      if (strOrNull(v.fill)) argv.push(`--fill=${v.fill}`);
      if (v.starter) {
        argv.push("--starter", `--guidance=${text("guidance")}`);
        if (text("nextSteps")) argv.push(`--next=${text("nextSteps")}`);
        if (text("grants")) argv.push(`--grants=${text("grants")}`);
      }
    } else if (verb === "add-session") {
      const s = v.pick;
      argv.push(`--harness=${s.harness}`, `--id=${s.session}`, `--label=${text("label")}`);
      for (const k of ["cwd", "job", "model", "effort", "account"]) if (strOrNull(s[k])) argv.push(`--${k}=${s[k]}`);
    }
  }
  argv.push("--json");
  return argv;
}

/**
 * The candidates the list shows while a name is typed: those whose label, folder, harness or machine holds it (case
 * aside), labels that start with it first, and the picked one always. No text: all of them.
 */
export function filterSessions(rows, text, picked = null) {
  const q = str(text).trim().toLowerCase();
  const all = arr(rows);
  if (!q) return all;
  const hay = (r) => [r.label, r.cwd, r.harness, r.machine ?? "this computer"].map((x) => str(x).toLowerCase());
  const hit = all.filter((r) => r.key === picked?.key || hay(r).some((h) => h.includes(q)));
  const starts = (r) => (str(r.label).toLowerCase().startsWith(q) ? 0 : 1);
  return hit.map((r, i) => [r, i]).sort((x, y) => starts(x[0]) - starts(y[0]) || x[1] - y[1]).map(([r]) => r);
}

/** argv for one machine's candidate sessions. */
export const sessionsArgv = () => ["ui", "act-plan", "sessions", "--json"];

/** argv, run where the app runs, that opens a just-saved seat's space: from the plan of the machine it was saved on. */
export const openSeatArgv = (label, machine = null) => ["ui", "app-open", "--show", str(label), ...(strOrNull(machine) ? ["--machine", machine] : [])];

/**
 * Every machine's candidates as one list: [{machine, sessions, error}] in machine order (this computer first) to rows
 * {key, machine, harness, session, label, state, cwd, job, model, effort}, and a note naming any machine that could not
 * be read. A session listed twice (the same harness seen from two machines) keeps its first machine.
 */
export function mergeSessions(replies) {
  const rows = [], seen = new Set(), failed = [];
  for (const r of arr(replies)) {
    if (r?.error) failed.push(`${r.machine ?? "this computer"}: ${r.error}`);
    for (const s of arr(r?.sessions)) {
      if (!strOrNull(s?.session) || !strOrNull(s?.harness)) continue;
      const id = `${s.harness}:${s.session}`;
      if (seen.has(id)) continue;
      seen.add(id);
      rows.push({ key: `${r.machine ?? "local"}|${id}`, machine: r.machine ?? null, harness: s.harness, session: s.session,
        label: str(s.label) || s.session.slice(0, 12), state: str(s.state), cwd: str(s.cwd), job: str(s.job), model: str(s.model), effort: str(s.effort),
        account: str(s.account) });
    }
  }
  return { rows, note: failed.length ? `not read: ${failed.join("; ")}` : null };
}

/** argv to apply a plan. The token stays in memory: it is never shown or logged. */
export function applyArgv(token, background = false) {
  if (!strOrNull(token)) throw new Error("no plan token");
  return ["ui", "act-apply", "--token", token, "--json", ...(background ? ["--background"] : [])];
}

/**
 * The verbs applied detached (`act-apply --background`) and followed with `act-status`: Herdr's exec ends a call at 30 s,
 * and these can run longer (a handoff waits for a checkpoint; `offline off` across shoals pushes its records and reads
 * every ask's GitHub state; `offline on` waits for its wakes). The CLI's ui_actions.DETACHED_TIMEOUT_S names the same.
 */
export const DETACHED = new Set(["handoff", "offline", "freeze"]);
export const isDetached = (verb) => DETACHED.has(verb);

/** The busy line while a detached apply runs. */
export function busyLabel(verb) {
  if (verb === "handoff") return "waiting for checkpoint and handoff";
  if (verb === "offline") return "recording the mode and listing asks";
  if (verb === "freeze") return "recording the freeze and waking roles";
  return "applying";
}

/** A detached run's status: by run id, else the newest for the target (a handoff's role or seat; an offline or freeze's shoal or scope). */
export function statusArgv(target, run = null, verb = null) {
  if (run) return ["ui", "act-status", "--run", run, "--json"];
  if (verb && verb !== "handoff") {
    return ["ui", "act-status", "--verb", verb, ...(target.scope ? [`--scope=${target.scope}`] : ["--shoal", target.shoal]), "--json"];
  }
  return ["ui", "act-status", ...(target.session ? [`--session=${target.session}`]
    : ["--shoal", target.shoal, `--role=${target.role}`]), "--json"];
}

/** Recent enough that opening the verb again shows how it ended (once per dialog), and not its form. */
export const RESUME_FINISHED_MS = 10 * 60 * 1000;

/**
 * What opening a detached verb does with the newest run the CLI found: "follow" one still running, "result" for one that
 * ended (a handoff's always; an offline or freeze's only when it ended in the last ten minutes and this dialog has not
 * shown it), else null (the form). `seen`: run ids this dialog already showed.
 */
export function resumeShows(verb, r, now = Date.now(), seen = null) {
  if (!r || r.kind !== "result" || !r.run) return null;
  if (r.running) return "follow";
  if (verb === "handoff") return "result";
  if (seen?.has?.(r.run)) return null;
  const ended = typeof r.finished === "number" && r.finished > 0 ? r.finished * 1000 : 0;
  return ended && now - ended <= RESUME_FINISHED_MS ? "result" : null;
}

/** Has a plan's token run out? `plannedAt` in ms; the CLI checks again on apply. */
export function planExpired(plan, now = Date.now()) {
  if (!plan || typeof plan.expiresS !== "number" || typeof plan.plannedAt !== "number") return false;
  return now >= plan.plannedAt + plan.expiresS * 1000;
}

// ---- replies

const ANSI = /\x1b\[[0-9;?]*[ -/]*[@-~]|\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)|\x1b[@-Z\\-_]/g;
/** Text as the dialog shows it: no terminal escapes, no carriage returns, tabs as spaces. */
export function plainText(s) {
  return str(s).replace(ANSI, "").replace(/\r\n?/g, "\n").replace(/\t/g, "    ").replace(/[\x00-\x08\x0b-\x1f\x7f]/g, "");
}

/** Text as lines for a monospace block, capped (a huge preview stays responsive). */
export function textLines(s, cap = 1500) {
  const lines = plainText(s).replace(/\n+$/, "").split("\n");
  if (lines.length <= cap) return lines;
  return [...lines.slice(0, cap), `... ${lines.length - cap} more lines`];
}

/**
 * A command shown in the dialog, broken at argument boundaries with shell continuations, so each line fits `width`.
 * Left to the text renderer, a long command wrapped inside and lost the spaces at its breaks
 * (`shoal handoff--spec ...shoal.json--only it-tune`, 2026-11-10). One argument longer than `width` keeps its own line.
 */
export function commandLines(s, width = 72) {
  const out = [];
  // the words of one `shlex.join` line: a single-quoted span (spaces and all) stays inside its word
  const words = (line) => {
    const ws = [];
    let w = "", quoted = false;
    for (const ch of line) {
      if (ch === "'") quoted = !quoted;
      if (ch === " " && !quoted) {
        if (w) ws.push(w);
        w = "";
      } else w += ch;
    }
    if (w) ws.push(w);
    return ws;
  };
  for (const line of str(s).split("\n")) {
    let cur = "";
    for (const word of words(line)) {
      if (cur && cur.length + 1 + word.length + 2 > width) {
        out.push(`${cur} \\`);
        cur = `  ${word}`;
      } else cur = cur ? `${cur} ${word}` : word;
    }
    out.push(cur);
  }
  return out.join("\n");
}

const lastLine = (s) => str(s).split(/\r?\n/).map((l) => plainText(l).trim()).filter(Boolean).pop() ?? "";
const clip = (s, n = 400) => (s.length > n ? `${s.slice(0, n - 1)}…` : s);

function parseJson(text) {
  const t = str(text).trim();
  if (!t) return null;
  try {
    return JSON.parse(t);
  } catch (_e) {
    // a stray line before the document (a warning on stdout): try the last line alone
    const last = t.split(/\r?\n/).pop();
    try {
      return JSON.parse(last);
    } catch (_e2) {
      return null;
    }
  }
}

function normRoles(d) {
  const shoals = [];
  const seen = new Set();
  for (const raw of arr(d.shoals)) {
    const s = obj(raw);
    const id = strOrNull(s?.id);
    if (!id || seen.has(id)) continue;
    seen.add(id);
    const roles = [];
    const slugs = new Set();
    for (const r of arr(s.roles)) {
      const o = obj(r);
      const slug = strOrNull(o?.slug);
      if (!slug || slugs.has(slug) || slug === "*") continue;
      slugs.add(slug);
      roles.push({ slug, host: strOrNull(o.host), needsYou: o.needs_you === true, status: strOrNull(o.status), doc: strOrNull(o.doc),
        ecosystem: strOrNull(o.ecosystem), account: strOrNull(o.account) });
    }
    shoals.push({ id, tag: strOrNull(s.tag) ?? shortShoal(id), roles, needsYou: roles.filter((r) => r.needsYou).length });
  }
  const ecosystems = arr(d.ecosystems).filter((e) => typeof e === "string" && e);
  const accounts = {};
  for (const [eco, list] of Object.entries(obj(d.accounts) ?? {})) {
    const names = arr(list).filter((x) => typeof x === "string" && x);
    if (names.length > 1) accounts[eco] = names;
  }
  const best = {};
  for (const [eco, b] of Object.entries(obj(d.account_best) ?? {})) {
    const name = strOrNull(obj(b)?.account);
    if (name && accounts[eco]?.includes(name)) best[eco] = { account: name, why: str(obj(b).why) };
  }
  const pb = obj(d.pool_best);
  const poolBest = pb && strOrNull(pb.ecosystem) && strOrNull(pb.account) ? { ecosystem: pb.ecosystem, account: pb.account, why: str(pb.why) } : null;
  return { kind: "roles", shoals, ...(ecosystems.length ? { ecosystems } : {}), ...(Object.keys(accounts).length ? { accounts } : {}),
    ...(Object.keys(best).length ? { accountBest: best } : {}), ...(poolBest ? { poolBest } : {}) };
}

/** The balancing pool's pick across providers, for a line under the provider choice ("" when the host made none). */
export function poolHint(roles) {
  const b = roles?.poolBest;
  return b ? `most quota headroom now: ${b.account} (provider ${b.ecosystem}; \`[accounts] exclude\` keeps a provider out)` : "";
}

/**
 * The form with the selection policy's account pre-selected (the host's quota balance: the account with the most paced
 * headroom, `shoal accounts`), once per provider: a choice the operator clears stays cleared. Unchanged when the provider
 * shows no account choice or the host made no suggestion.
 */
export function suggestAccount(form, roles, current = null) {
  if (!form || form.values.accountSuggested || strOrNull(form.values.account)) return form;
  const opts = accountOptions(form, roles, current);
  const eco = strOrNull(form.values.ecosystem) ?? strOrNull(current);
  const best = opts.length ? obj(roles?.accountBest)?.[eco] : null;
  if (!best) return form;
  return { ...form, values: { ...form.values, account: best.account, accountSuggested: true } };
}

/** Why the suggested account was picked, for the line under the choice ("" when none was). */
export function accountWhy(form, roles, current = null) {
  const eco = strOrNull(form?.values?.ecosystem) ?? strOrNull(current);
  const best = obj(roles?.accountBest)?.[eco];
  return best && accountOptions(form, roles, current).length ? `suggested: ${best.account} (${best.why})` : "";
}

/**
 * The account choice of a form: the accounts on this host of the provider it will run on (the one picked, else the
 * role's own), first the default (named after the provider). [] when that provider has one account, which hides the
 * field: an operator with one account per provider sees nothing new.
 */
export function accountOptions(form, roles, current = null) {
  const eco = strOrNull(form?.values?.ecosystem) ?? strOrNull(current);
  return eco ? arr(obj(roles?.accounts)?.[eco]) : [];
}

/** A provider choice's options: those the host has in use, when it says (the roles reply), else all. */
export function providerOptions(options, roles) {
  const on = arr(roles?.ecosystems);
  return on.length ? arr(options).filter((o) => on.includes(o)) : arr(options);
}

function normAsks(list) {
  return arr(list).map(obj).filter((a) => a && strOrNull(a.role)).map((a) => ({
    role: strOrNull(a.role),
    host: strOrNull(a.host),
    asks: arr(a.asks).map(str).filter((x) => x.trim()),
    // per ask: its id (a short hash of its text, from shoal), which an answer names it by, kept beside the asks a blank
    // one is dropped from; [] from an older shoal, or when the lists do not line up
    ids: arr(a.ids).length === arr(a.asks).length
      ? arr(a.asks).map((x, i) => [str(x), str(arr(a.ids)[i])]).filter(([x]) => x.trim()).map(([, i]) => i) : [],
    question: a.question === true,
    saysWaiting: a.says_waiting === true,
    // a wait it recorded on you (user-auth, user-design, user-feedback) and what it holds: "" when none
    waits: str(a.waits ?? ""),
    // per ask: the issues and PRs it names, http(s) only
    links: arr(a.links).map((l) => arr(l).map(obj).filter((x) => x && strOrNull(x.text) && /^https?:\/\//i.test(str(x.url)))
      .map((x) => ({ text: str(x.text), url: str(x.url) }))),
    // per ask: its answer set (grant, defer, delegate, deny), the choices a prompting role's question tool offers
    options: arr(a.options).map((o) => arr(o).map(str).filter((x) => x.trim())),
    // its turns are headless (Codex, Muse): no question tool, so it is answered only here
    headless: a.headless === true,
  }));
}

/**
 * One CLI reply, from an exec result {code, stdout, stderr} or the Error an exec rejected with,
 * as {kind: "roles" | "plan" | "result" | "view" | "error", ...}. `expect`: the kind the call
 * wants ("roles", "plan", "result", "view"; a plan call may also get a view for a read-only verb);
 * anything else is an error. Unparsable output is an error showing the last stderr line.
 */
export function parseReply(r, expect = null) {
  if (r instanceof Error || !r || typeof r !== "object" || typeof r.code !== "number") {
    return { kind: "error", error: clip(`could not run shoal: ${str(r?.message ?? r) || "no reply"}`) };
  }
  const d = obj(parseJson(r.stdout));
  if (d && d.kind === KINDS.error) {
    const refused = obj(d.refused) ? Object.fromEntries(Object.entries(d.refused).map(([k, v]) => [str(k), str(v)])) : null;
    return { kind: "error", error: clip(plainText(str(d.error)).trim() || `exit ${r.code}`), code: r.code, ...(refused ? { refused } : {}) };
  }
  if (!d) {
    const why = lastLine(r.stderr) || lastLine(r.stdout) || "no output";
    return { kind: "error", error: clip(r.code === 0 ? `unreadable reply: ${why}` : `exit ${r.code}: ${why}`), code: r.code };
  }
  if (typeof d.v === "number" && d.v !== 1) return { kind: "error", error: `reply v${d.v} is not supported (v1)` };
  let out = null;
  if (d.kind === KINDS.roles) out = normRoles(d);
  else if (d.kind === KINDS.plan) {
    out = {
      kind: "plan",
      verb: strOrNull(d.verb),
      shoal: strOrNull(d.shoal),
      role: strOrNull(d.role),
      command: str(d.command),
      preview: str(d.preview),
      cost: plainText(str(d.cost)).trim(),
      confirm: d.confirm !== false,
      token: strOrNull(d.token),
      progress: strOrNull(d.progress),
      expiresS: typeof d.expires_s === "number" && d.expires_s > 0 ? d.expires_s : null,
      summary: arr(d.summary).map(str).filter((x) => x.trim()),
    };
  } else if (d.kind === KINDS.result) {
    const rc = typeof d.rc === "number" ? d.rc : r.code;
    out = { kind: "result", rc, ok: rc === 0, command: str(d.command), output: str(d.output),
      running: d.running === true, run: strOrNull(d.run), progress: strOrNull(d.progress), verb: strOrNull(d.verb),
      finished: typeof d.finished === "number" ? d.finished : null };
  } else if (d.kind === KINDS.view) {
    out = { kind: "view", verb: strOrNull(d.verb), shoal: strOrNull(d.shoal), role: strOrNull(d.role), text: str(d.text) };
    if (Array.isArray(d.asks)) out.asks = normAsks(d.asks);
    if (Array.isArray(d.sessions)) out.sessions = d.sessions.filter((s) => obj(s));
    if (d.verb === "queue") out.queue = normQueue(d);
  }
  if (!out) return { kind: "error", error: clip(`unexpected reply${d.kind ? ` (${d.kind})` : ""}`), code: r.code };
  if (out.kind !== "result" && r.code !== 0) {
    return { kind: "error", error: clip(`exit ${r.code}: ${lastLine(r.stderr) || "no error text"}`), code: r.code };
  }
  if (expect) {
    const ok = expect === "plan" ? out.kind === "plan" || out.kind === "view" : out.kind === expect;
    if (!ok) return { kind: "error", error: `unexpected reply (${out.kind}, wanted ${expect})`, code: r.code };
  }
  if (out.kind === "plan" && !out.token) return { kind: "error", error: "the plan came without a token: nothing to apply" };
  return out;
}

// ---- where the dialog was opened

/** "alpha-20261101-000000" -> "alpha" (a shoal id's tag when the CLI gives none). */
export const shortShoal = (id) => str(id).replace(/-\d{8}-\d{6}$/, "");

/** A `shoal.pane` label as {shoal, role}: role null for overview and ledger; null for standalone. */
export function parsePaneLabel(label) {
  const s = strOrNull(label);
  if (!s) return null;
  const i = s.indexOf("/");
  if (i <= 0) return null;
  const shoal = s.slice(0, i);
  const role = s.slice(i + 1);
  if (shoal === "standalone") return null;
  return { shoal, role: role && !NOT_ROLES.has(role) ? role : null };
}

/** A terminal's labels object (terminals() rows; tolerant of a missing one). */
const labelsOf = (t) => obj(t?.labels) ?? {};

/**
 * The space a core terminal shows in. Remote terminals' addresses carry a `<machine>/` prefix and
 * their `herdr.space` label holds that machine's local id, which spaces() prefixes the same way.
 */
export function terminalSpace(t, spaces) {
  const local = strOrNull(labelsOf(t)["herdr.space"]);
  if (!local) return null;
  const addr = str(t?.address);
  const slash = addr.lastIndexOf("/");
  const prefix = slash > 0 ? addr.slice(0, slash) : null;
  const list = arr(spaces);
  const ids = prefix ? [`${prefix}/${local}`, local] : [local];
  for (const id of ids) {
    const sp = list.find((s) => s && s.id === id);
    if (sp) return sp;
  }
  return null;
}

const machineOfSpace = (sp) => (sp ? (typeof sp.machine === "string" && sp.machine ? sp.machine : null) : undefined);

/**
 * The machine a shoal's role card lives on: the role's own card, else any card of that shoal
 * (overview, ledger, another role). undefined when no card is open (null is this computer).
 */
export function machineFor(shoal, role, terminals, spaces) {
  if (!strOrNull(shoal)) return undefined;
  const rows = arr(terminals).filter((t) => {
    const p = parsePaneLabel(labelsOf(t)[PANE_LABEL]);
    return p && p.shoal === shoal;
  });
  const own = role ? rows.find((t) => parsePaneLabel(labelsOf(t)[PANE_LABEL]).role === role) : null;
  for (const t of own ? [own, ...rows] : rows) {
    const sp = terminalSpace(t, spaces);
    if (sp) return machineOfSpace(sp);
  }
  return undefined;
}

/**
 * The shoal and role of the focused card: focused().terminal, else the focused pane's terminal
 * (panes()), else the agent an agent block shows. The machine is the focused space's.
 */
export function focusContext(focused, terminals, spaces, panes = []) {
  const f = obj(focused);
  if (!f) return null;
  const paneTerm = f.pane ? obj(arr(panes).find((p) => p && p.pane === f.pane))?.terminal ?? null : null;
  const addr = strOrNull(f.terminal) ?? strOrNull(f.shown) ?? strOrNull(paneTerm) ?? strOrNull(f.agent);
  if (!addr) return null;
  const t = arr(terminals).find((x) => x && x.address === addr);
  const label = str(labelsOf(t)[PANE_LABEL]);
  const p = parsePaneLabel(label);
  if (!p && label.startsWith("standalone/") && label.length > 11) {
    const sp = arr(spaces).find((s) => s && s.id === f.space) ?? terminalSpace(t, spaces);
    return { shoal: null, role: null, session: label.slice(11), machine: machineOfSpace(sp) ?? null, from: "focus" };
  }
  if (!p) return null;
  const sp = arr(spaces).find((s) => s && s.id === f.space) ?? terminalSpace(t, spaces);
  return { shoal: p.shoal, role: p.role, machine: machineOfSpace(sp) ?? null, from: "focus" };
}

/** {shoal, role, machine} the dialog was opened with (props), or null. */
export function propsContext(p) {
  const o = obj(p);
  const shoal = strOrNull(o?.shoal);
  const scope = strOrNull(o?.scope);
  const session = strOrNull(o?.session);
  if (!shoal && !scope && !session) return null;
  const machine = typeof o.machine === "string" && o.machine ? o.machine : null;
  return { shoal, role: strOrNull(o.role), scope, session, machine, from: "props", machineGiven: "machine" in o };
}

/**
 * Where a handoff runs: `restart` launches a session where it runs and refuses a role on another host, so it goes to the
 * role's own host when that is a machine here, or to this computer when the role is here; else the usual machine.
 */
export function handoffMachine(role, machineNames, fallback, thisHost = null) {
  const host = strOrNull(role?.host);
  if (!host) return fallback;
  if (thisHost && host === thisHost) return null;
  return arr(machineNames).includes(host) ? host : fallback;
}

/** The first shoal with a needs-you role, and that role; else the first shoal. */
export function firstNeedsYou(roles) {
  const shoals = arr(roles?.shoals);
  for (const s of shoals) {
    const r = s.roles.find((x) => x.needsYou);
    if (r) return { shoal: s.id, role: r.slug, from: "needs-you" };
  }
  return shoals.length ? { shoal: shoals[0].id, role: null, from: "first" } : null;
}

/**
 * The starting selection: props, else the focused card, else (once the roles list is in) the
 * first needs-you role. Pure; `env` = {props, focused, terminals, spaces, panes}.
 */
export function preselect(env) {
  return propsContext(env?.props) ?? focusContext(env?.focused, env?.terminals, env?.spaces, env?.panes) ?? null;
}

/**
 * The selection checked against the roles list: an unknown shoal falls back to the first
 * needs-you role (or the first shoal); an unknown role is dropped. `*` is kept (msg uses it).
 */
export function settleSelection(sel, roles) {
  const shoals = arr(roles?.shoals);
  if (!shoals.length) return sel ? { ...sel } : { shoal: null, role: null };
  const s = sel?.shoal ? shoals.find((x) => x.id === sel.shoal) : null;
  if (!s) {
    const f = firstNeedsYou(roles);
    return { ...(sel ?? {}), shoal: f.shoal, role: f.role, from: f.from };
  }
  const role = sel.role === "*" || s.roles.some((r) => r.slug === sel.role) ? sel.role : null;
  return { ...sel, role };
}

/** The machine to run a verb on: the role's card, else the shoal's cards, else where the dialog started. */
export function targetMachine(target, terminals, spaces, fallback = null) {
  const role = target?.role && target.role !== "*" ? target.role : null;
  const m = machineFor(target?.shoal, role, terminals, spaces);
  return m === undefined ? fallback ?? null : m;
}

// ---- screens and keys

/**
 * Screens: "menu" (verb buttons only), "form" (a write verb's fields), "busy" (a call in flight),
 * "plan" (preview, cost, Confirm), "result" (rc and output), "view" (read-only text), "error".
 * Esc goes back one step, and closes from the menu.
 */
export function backStep(screen, verb) {
  if (isQueue(verb) && ["plan", "error", "result", "busy"].includes(screen)) return "queue";
  switch (screen) {
    case "menu": return "close";
    case "plan": return "form";
    case "error": return isWrite(verb) ? "form" : "menu";
    case "result": return isWrite(verb) ? "form" : "menu";
    case "busy": return isWrite(verb) ? "form" : "menu";
    default: return "menu";
  }
}

/** What a key does on a screen: "close", "back", "preview", "confirm", "next-field", "prev-field" or null. */
export function keyAction(keystroke, screen, opts = {}) {
  const k = str(keystroke);
  if (k === "escape") return screen === "menu" ? "close" : "back";
  if (k === "enter") {
    if (screen === "form") return "preview";
    if (screen === "plan" && opts.canConfirm) return "confirm";
    return null;
  }
  if (screen === "form" && (k === "tab" || k === "shift-tab")) return k === "tab" ? "next-field" : "prev-field";
  return null;
}

/**
 * What the asks view's Answer does: Message to that role, wake on, the text box empty. A reply to one ask (`n`) names
 * it, and a choice from its answer set (`choice`) fills the answer in, left open for a condition or a reviewer's name.
 */
export function answerTarget(target, ask, now = new Date(), n = null, choice = null) {
  const text = Number.isInteger(n) ? `${answerPrefix(ask, n)} ${choice ? `${choice}. ` : ""}` : null;
  return {
    target: { ...target, role: ask.role },
    form: newForm("msg", now, { wake: true, ...(text ? { text } : {}) }),
  };
}

// ---- naming an ask: a role re-raises and reorders its asks, so an answer that names an ask by number alone can land on
// another ask by the time it is read (measured 2026-11-25: both of a role's merge asks were replaced at the same numbers
// three minutes after an answer). Each answer line names its ask by its id and its opening words too; the role's
// `next` matches on those (shoal/ask_answers.py, which this mirrors: LEAD_WORDS, LEAD_CHARS, norm).

const LEAD_WORDS = 8;
const LEAD_CHARS = 60;
const normAsk = (t) => str(t).replace(/\s+/g, " ").trim().replace(/"/g, "'");

/** An ask's opening words, at most LEAD_WORDS words and LEAD_CHARS characters (ask_answers.ask_lead). */
export function askLead(text) {
  const t = normAsk(text);
  let out = "";
  for (const w of t.split(" ").slice(0, LEAD_WORDS)) {
    const next = `${out} ${w}`.trim();
    if (next.length > LEAD_CHARS) break;
    out = next;
  }
  return out || t.slice(0, LEAD_CHARS);
}

/** `re ask 2 [a1b2c3] "Merge PR #12 ...":` for ask n of a card (its id left out when shoal sent none). */
export function answerPrefix(card, n) {
  const ask = arr(card?.asks)[n - 1];
  const id = str(arr(card?.ids)[n - 1]);
  const lead = ask === undefined ? "" : askLead(ask);
  return `re ask ${n}${/^[0-9a-f]{4,16}$/.test(id) ? ` [${id}]` : ""}${lead ? ` "${lead}"` : ""}:`;
}

/** What the Asks view says under a role's name: how its asks reach it, and for an open question in its session, that
 *  an answer sent here closes that question (its watcher stops the turn and resumes it with the answer). */
export function askWhy(a) {
  if (a?.question) {
    return "a question is open in its session: answer it in its chat (attach to its card), or here: Submit answers "
      + "closes that question, its turn stopped and resumed with your answer (unless a client is attached; a note "
      + "that names no ask waits for the chat)";
  }
  if (a?.headless && arr(a.asks).length) return "its turns are headless (no question tool): answer each ask here, from its choices";
  if (a?.saysWaiting) return "says it waits on you, with no prompt: answer by mail with a wake";
  if (a?.waits) return `it waits on you (${a.waits}): answer by mail with a wake`;
  return "";
}

// ---- batch answers: a choice and/or a note per ask, sent as one message (the way a question tool collects every
// question's answer before one submit)

/** The key of one ask's answer in the batch: its role and number, with its text, so an ask replaced by another at the
 *  same number does not inherit the old one's answer. */
export const answerKey = (shoal, role, n, ask) => `${str(shoal)}|${str(role)}|${n}|${str(ask)}`;

/** One ask's answer, with `choice` toggled: picking the chosen one again clears it. */
export function toggleChoice(picks, key, choice) {
  const was = picks?.[key] ?? {};
  return { ...(picks ?? {}), [key]: { ...was, choice: was.choice === choice ? null : choice } };
}

/** One ask's answer, with its note set (free text, kept as typed). */
export function setNote(picks, key, text) {
  return { ...(picks ?? {}), [key]: { ...(picks?.[key] ?? {}), text: str(text) } };
}

const noteOf = (p) => str(p?.text).replace(/\s+/g, " ").trim();
const answered = (p) => Boolean(p?.choice) || Boolean(noteOf(p));

/**
 * The one message a role's batch sends: a line per answered ask, in ask order,
 * `re ask <n> [<id>] "<opening words>": <choice>. <note>` (either part alone when only one is given), the form the
 * role's `next` matches to its asks. Unanswered asks are left out; "" when none is answered.
 */
export function batchAnswerText(shoal, card, picks) {
  const lines = [];
  arr(card?.asks).forEach((ask, j) => {
    const p = picks?.[answerKey(shoal, card.role, j + 1, ask)];
    if (!answered(p)) return;
    const parts = [p.choice ? `${p.choice}.` : "", noteOf(p)].filter(Boolean);
    lines.push(`${answerPrefix(card, j + 1)} ${parts.join(" ")}`);
  });
  return lines.join("\n");
}

/** How many of a role's asks have an answer in the batch. */
export const answeredCount = (shoal, card, picks) =>
  arr(card?.asks).filter((ask, j) => answered(picks?.[answerKey(shoal, card.role, j + 1, ask)])).length;

/** The batch without one role's answers (after they were sent, or on Clear). */
export function clearRole(picks, shoal, role) {
  const pre = `${str(shoal)}|${str(role)}|`;
  return Object.fromEntries(Object.entries(picks ?? {}).filter(([k]) => !k.startsWith(pre)));
}

// ---- dialog size: the platform sizes an overlay when it opens (mod.json, or the opener's width/height) and has no
// resize by drag, so the dialog offers three sizes and reopens itself at the one picked, remembered for the person

export const SIZE_KEY = "shoal-actions.size";
export const SIZES = {
  normal: { width: 640, height: 600, label: "normal" },
  large: { width: 0.72, height: 0.86, label: "large" },
  full: { width: 0.96, height: 0.94, label: "full" },
};
const SIZE_ORDER = ["normal", "large", "full"];

/** A stored or given size name, "normal" for anything else. */
export const sizeName = (v) => (Object.prototype.hasOwnProperty.call(SIZES, v) ? v : "normal");

/** The size after `name` in the toggle's cycle (normal, large, full, normal). */
export const nextSize = (name) => SIZE_ORDER[(SIZE_ORDER.indexOf(sizeName(name)) + 1) % SIZE_ORDER.length];

/**
 * The verb a reopen carries: the one shown when it is a view or the queue, else the one the dialog was opened on and has
 * not reached yet (`pending`: it waits for the roles list). A dialog opened from a row's badge on Asks reopens at once
 * at the person's remembered size, before the roles list lands, and that reopen dropped the verb: the badge opened the
 * plain actions list (2026-11-24).
 */
export function resizeVerb(verb, pending = null) {
  if (isView(verb) || isQueue(verb)) return verb;
  return !verb && (isView(pending) || isQueue(pending)) ? pending : null;
}

/**
 * What the dialog says when it was opened on one role's Asks (its row's badge) and the role has nothing to answer
 * there: no ask recorded, no question open, no wait on you. The dialog then shows the role's actions with this line;
 * null when the view has something for that role (or the dialog was not opened for one).
 */
export function asksFallback(view, role) {
  if (!role || !Array.isArray(view?.asks)) return null;
  if (view.asks.some((a) => a?.role === role)) return null;
  return `${role} has no asks recorded, no question open and no wait on you: its other actions are below`;
}

/**
 * The overlay that reopens this dialog at size `name`, on the same target and verb, carrying the batch's answers, so a
 * resize loses nothing typed.
 */
export function resizeSpec(name, target, verb, picks, machine = null) {
  const size = SIZES[sizeName(name)];
  const t = target ?? {};
  return {
    mod: MOD, kind: "dialog", width: size.width, height: size.height,
    props: { size: sizeName(name), shoal: t.shoal ?? null, role: t.role ?? null, scope: t.scope ?? null,
             session: t.session ?? null, machine, verb: verb ?? null, answers: picks ?? {} },
  };
}

/** Short words for the result line. */
export function resultLine(res) {
  if (!res) return "";
  return res.ok ? "done (rc 0)" : `failed (rc ${res.rc})`;
}

// ---- fixture mode

/**
 * An answer from the bundled fixtures for one CLI argv, in the CLI's own reply shape
 * ({code, stdout, stderr}), so fixture mode exercises parseReply too. A plan's command is rebuilt
 * from the argv (the fixture keeps its preview); a field value containing "fail" gets the error
 * fixture. `last`: the last plan shown (its command goes on the result).
 */
export function fixtureReply(fx, argv, last = null) {
  const a = arr(argv).map(str).filter((x) => x !== "--no-preview"); // the fixture has no dry run to skip
  const reply = (doc, code = 0, stderr = "") => ({ code, stdout: JSON.stringify(doc), stderr });
  const err = (doc) => reply(doc ?? { v: 1, kind: KINDS.error, error: "fixture: error" }, 2, "shoal: error");
  if (a[0] !== "ui") return err();
  if (a[1] === "act-apply") {
    const doc = { ...(fx?.result ?? {}) };
    if (last?.command) doc.command = last.command;
    return reply(doc);
  }
  if (a[1] === "app-open") return { code: 0, stdout: "", stderr: "" };
  if (a[1] !== "act-plan") return err();
  const verb = a[2];
  if (verb === "roles") return reply(fx?.roles ?? { v: 1, kind: KINDS.roles, shoals: [] });
  const opt = (name) => {
    const eq = a.find((x) => x.startsWith(`--${name}=`));
    if (eq) return eq.slice(name.length + 3);
    const i = a.indexOf(`--${name}`);
    return i >= 0 && i + 1 < a.length && !a[i + 1].startsWith("--") ? a[i + 1] : null;
  };
  if (a.some((x) => /^--(text|item|note|until)=.*fail/i.test(x))) return err(fx?.error);
  const shoal = opt("shoal");
  const role = opt("role");
  if (verb === "queue-set" && fx?.plans?.[verb]) {
    if (a.some((x) => /^--order=.*fail/i.test(x))) return err(fx?.refusedQueue);
    return reply({ ...fx.plans[verb], shoal, role, command: ["shoal", "queue-order", "--shoal", str(shoal), "--to", str(role), `--next=${opt("order") ?? ""}`].join(" ") });
  }
  if (fx?.views?.[verb]) {
    return reply({ ...fx.views[verb], shoal, role });
  }
  const plan = fx?.plans?.[verb];
  if (!plan) return err({ v: 1, kind: KINDS.error, error: `fixture: no ${verb} plan` });
  const shell = (s) => (/^[\w@%+=:,./*#-]+$/.test(s) ? s : `'${s.replace(/'/g, "'\\''")}'`);
  const rest = a.slice(3).filter((x) => x !== "--json");
  const words = [];
  for (let i = 0; i < rest.length; i++) {
    const x = rest[i];
    if (x === "--role" || x.startsWith("--role=")) {
      words.push("--to", x.includes("=") ? x.slice(7) : rest[++i]);
    } else if (x === "--state") {
      words.unshift(rest[++i]);
    } else words.push(x);
  }
  const command = ["shoal", verb, ...words].map(shell).join(" ");
  let cost = str(plan.cost);
  if (verb === "msg" && !a.includes("--wake")) cost = "";
  if (verb === "freeze" && a.includes("--no-wake")) cost = "";
  return reply({ ...plan, verb, shoal, role, command, cost });
}

// ---- look

/** The dialog's colors from theme(), with fallbacks so a partial theme still reads. */
export function palette(t = {}) {
  const c = obj(t) ?? {};
  const pick = (...names) => names.map((n) => c[n]).find((v) => typeof v === "string" && v) ?? null;
  return {
    bg: pick("popover", "surface", "background") ?? "#101418",
    panel: pick("surface", "raised", "popover") ?? "#161b21",
    raised: pick("raised", "surface") ?? "#1c232b",
    hover: pick("hover", "raised") ?? "#232c35",
    selected: pick("selected", "hover") ?? "#26323d",
    code: pick("background", "canvas") ?? "#0b0e12",
    border: pick("border") ?? "#2a333c",
    input: pick("input", "border") ?? "#3a4652",
    ink: pick("foreground") ?? "#d4d4d4",
    muted: pick("muted", "foreground") ?? "#a0a0a0",
    dim: pick("dim", "muted") ?? "#707070",
    accent: pick("accent") ?? "#4ea3ff",
    accentFg: pick("accent_foreground", "background") ?? "#0b0e12",
    solid: pick("solid", "accent") ?? "#d4d4d4",
    solidFg: pick("solid_foreground", "background") ?? "#0b0e12",
    blocked: pick("blocked", "ansi9", "ansi1") ?? "#ff4f9a",
    working: pick("working", "ansi3") ?? "#ffb547",
    amber: pick("ansi11", "ansi3", "working") ?? "#ffb547",
    red: pick("ansi9", "ansi1", "blocked") ?? "#ff4d5e",
    violet: pick("ansi13", "ansi5") ?? "#b48cff",
    green: pick("done", "ansi10", "ansi2") ?? "#50d090",
  };
}

/** "#rrggbb" with an alpha (0..1) as "#rrggbbaa". */
export function withAlpha(hex, a) {
  let h = str(hex).replace("#", "");
  if (h.length === 3) h = h.split("").map((x) => x + x).join("");
  const n = Math.round(Math.min(1, Math.max(0, Number(a) || 0)) * 255).toString(16).padStart(2, "0");
  return `#${h.slice(0, 6)}${n}`;
}

// ---- the queue manager (verb "queue")
//
//   shoal ui act-plan queue --shoal ID --role SLUG --json
//     -> {"kind":"shoal-act-view","verb":"queue","fill","next_max","queue":[row],"candidates":[row],"transfers","order","verbs"}
//     row: {item, key, src: held|offer|board|released|other, title, url, owner?, how?, blocked?, active?, by?, prio?}
//   shoal ui act-plan queue-set --shoal ID --role SLUG --order=a,b --drop=c --blocked=item=why --json
//     -> a plan (several verbs under one token), or an error with {refused: {item: reason}}
// The draft is the dialog's proposed queue; nothing is written until the plan is confirmed.

/** Where a candidate comes from, in the order the list shows them, with its tag. */
export const QUEUE_SRCS = ["offer", "held", "board", "released", "other"];
export const SRC_LABEL = { offer: "offered", held: "held", board: "board", released: "released", other: "another role's" };

/** A source's color: another role's items stand apart (violet), so a move between roles is plain. */
export function srcColor(src, c) {
  return { offer: c.accent, held: c.green, board: c.muted, released: c.amber, other: c.violet }[src] ?? c.dim;
}

const keyOf = (item) => str(item).trim().toLowerCase().replace(/:[a-z-]+$/, "");

function normRow(r) {
  const x = obj(r);
  if (!x || !strOrNull(x.item)) return null;
  const src = QUEUE_SRCS.includes(x.src) ? x.src : "board";
  return {
    item: str(x.item).trim(),
    key: strOrNull(x.key) ?? keyOf(x.item),
    src,
    title: str(x.title),
    url: /^https:\/\//i.test(str(x.url)) ? str(x.url) : null,
    owner: strOrNull(x.owner),
    how: strOrNull(x.how),
    blocked: strOrNull(x.blocked),
    active: x.active === true,
    by: strOrNull(x.by),
    prio: typeof x.prio === "number" ? x.prio : null,
    kind: strOrNull(x.kind),
    reason: strOrNull(x.reason),
  };
}

/** The queue view's reply, normalized. */
export function normQueue(d) {
  const verbs = obj(d.verbs) ?? {};
  return {
    role: strOrNull(d.role),
    fill: strOrNull(d.fill) ?? "self",
    nextMax: typeof d.next_max === "number" && d.next_max > 0 ? d.next_max : 3,
    queue: arr(d.queue).map(normRow).filter(Boolean),
    candidates: arr(d.candidates).map(normRow).filter(Boolean),
    transfers: arr(d.transfers).map(obj).filter((t) => t && strOrNull(t.item))
      .map((t) => ({ item: str(t.item), from: strOrNull(t.from), to: strOrNull(t.to), status: strOrNull(t.status) ?? "pending" })),
    order: obj(d.order) ? { order: arr(d.order.order).map(str), status: strOrNull(d.order.status) ?? "pending" } : null,
    // false only when the CLI says the verb is missing: an older CLI that says nothing is not held back here
    verbs: { transfer: verbs.transfer !== false, queueOrder: verbs["queue-order"] !== false },
  };
}

/** A fresh draft: the role's next items as they are, nothing dropped, picked or marked. */
export function newDraft(q) {
  return { rows: arr(q?.queue).filter((r) => !r.active).map((r) => ({ ...r })), dropped: [], blocked: {}, picked: null, refused: {} };
}

const findRow = (d, key) => d.rows.findIndex((r) => r.key === key);

/** Picks a row or candidate to place (click a slot next); picking it again unpicks it. */
/**
 * The queue key a `pick` prop names: a row or candidate whose key or item matches it (owner, case and verb aside, so
 * the Board tab's `repo#n` finds `owner/repo#n`), else null.
 */
export function pickKey(q, want) {
  const norm = (s) => str(s).toLowerCase().split(":")[0].replace(/^[^/#]+\/(?=[^/]+#)/, "");
  const w = norm(want);
  if (!w) return null;
  const rows = [...arr(q?.queue), ...arr(q?.candidates)];
  return rows.find((r) => norm(r.key) === w || norm(r.item) === w)?.key ?? null;
}

export function draftPick(d, key) {
  return { ...d, picked: d.picked === key ? null : key };
}

/**
 * Places `key` at `pos` (0 = first next item): a row moves, a candidate or a dropped row joins. The pick clears.
 * An unknown key changes nothing.
 */
export function draftPlace(d, q, key, pos) {
  const rows = d.rows.slice();
  let dropped = d.dropped;
  let row = null;
  const at = findRow(d, key);
  if (at >= 0) [row] = rows.splice(at, 1);
  else {
    row = dropped.find((r) => r.key === key) ?? arr(q?.candidates).find((r) => r.key === key) ?? null;
    dropped = dropped.filter((r) => r.key !== key);
  }
  if (!row) return { ...d, picked: null };
  const p = Math.max(0, Math.min(rows.length, Number.isInteger(pos) ? pos : rows.length));
  rows.splice(p, 0, { ...row });
  return { ...d, rows, dropped, picked: null };
}

/** Moves a row up (-1) or down (+1). */
export function draftMove(d, key, delta) {
  const at = findRow(d, key);
  const to = at + delta;
  if (at < 0 || to < 0 || to >= d.rows.length) return d;
  const rows = d.rows.slice();
  [rows[at], rows[to]] = [rows[to], rows[at]];
  return { ...d, rows };
}

/** Takes a row out: one the queue had is dropped (Undo brings it back); a placed candidate goes back to the candidates. */
export function draftRemove(d, q, key) {
  const at = findRow(d, key);
  if (at < 0) return d;
  const row = d.rows[at];
  const rows = d.rows.filter((r) => r.key !== key);
  const blocked = { ...d.blocked };
  delete blocked[row.item];
  const had = arr(q?.queue).some((r) => r.key === key && !r.active);
  return { ...d, rows, blocked, picked: d.picked === key ? null : d.picked, dropped: had ? [...d.dropped, row] : d.dropped };
}

/** Marks a row blocked with what it waits on; an empty reason clears it. */
export function draftBlock(d, item, reason) {
  const blocked = { ...d.blocked };
  const why = str(reason).trim();
  if (why) blocked[item] = why;
  else delete blocked[item];
  return { ...d, blocked };
}

/** Whether the draft differs from the queue as read. */
export function draftChanged(d, q) {
  const was = arr(q?.queue).filter((r) => !r.active).map((r) => r.key);
  const now = d.rows.map((r) => r.key);
  return d.dropped.length > 0 || Object.keys(d.blocked).length > 0 || was.length !== now.length || was.some((k, i) => k !== now[i]);
}

/** The candidates not in the draft, by source then as read, whose item, title, owner or source holds `text`. */
export function draftCandidates(d, q, text = "") {
  const placed = new Set(d.rows.map((r) => r.key));
  const t = str(text).trim().toLowerCase();
  const hit = (r) => !t || [r.item, r.title, r.owner, SRC_LABEL[r.src], r.src].some((x) => str(x).toLowerCase().includes(t));
  const order = (r) => QUEUE_SRCS.indexOf(r.src);
  return arr(q?.candidates).filter((r) => !placed.has(r.key) && hit(r))
    .map((r, i) => [r, i]).sort((a, b) => order(a[0]) - order(b[0]) || a[1] - b[1]).map(([r]) => r);
}

/** Why the draft cannot be planned yet, or null. */
export function draftProblem(d, q) {
  if (!draftChanged(d, q)) return "no change to the queue yet";
  const own = d.rows.filter((r) => r.src !== "other").length;
  if (own > q.nextMax) return `at most ${q.nextMax} next items (the group's next_max): drop ${own - q.nextMax}`;
  if (!q.verbs.queueOrder) return "this host's shoal has no queue-order yet: the layout can be planned once it lands";
  if (!q.verbs.transfer && d.rows.some((r) => r.src === "other")) return "this host's shoal has no transfer yet: another role's item cannot move";
  return null;
}

/** The transfers still pending into or out of this role, by item key. */
export function pendingTransfers(q) {
  return new Map(arr(q?.transfers).filter((t) => t.status === "pending").map((t) => [keyOf(t.item), t]));
}

/** argv for the draft's plan (queue-set). */
export function queueSetArgv(target, d) {
  const why = validate("queue", target);
  if (why) throw new Error(why);
  const argv = ["ui", "act-plan", "queue-set", "--shoal", target.shoal, `--role=${target.role}`, `--order=${d.rows.map((r) => r.item).join(",")}`];
  if (d.dropped.length) argv.push(`--drop=${d.dropped.map((r) => r.item).join(",")}`);
  for (const [item, why] of Object.entries(d.blocked)) argv.push(`--blocked=${item}=${why}`);
  argv.push("--json");
  return argv;
}

/** A refused plan's reasons on the draft's rows (by item, as the CLI names them). */
export function draftRefused(d, refused) {
  const r = obj(refused) ?? {};
  const out = {};
  for (const [item, why] of Object.entries(r)) out[keyOf(item)] = str(why);
  return { ...d, refused: out };
}
