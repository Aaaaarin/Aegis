// Aegis operator console.
// WebSocket drives the instant live feed; a 1s poll of /admin/state drives
// gauges, agent cards, the HOLD queue and control status (belt-and-braces).
//
// Two rules hold throughout this file:
//
// 1. NOTHING agent-supplied is ever written as markup. Every interpolated value
//    goes in through textContent. An agent_id of `<img src=x onerror=...>` was
//    previously stored verbatim and rendered into the operator console, which
//    handed a compromised agent the kill switch. Unknown agents are logged too,
//    so the payload needed no valid identity.
// 2. Every control is gated by the operator's role, and the server gates it
//    again. The UI hiding a button is a courtesy; the 403 is the control.

const $ = (id) => document.getElementById(id);
const money = (n) => "$" + Math.round(Number(n) || 0).toLocaleString();
const clock = (t) => new Date((Number(t) || 0) * 1000).toLocaleTimeString();

let spendChart, session = null, feedCache = new Map(), lastState = null;

// ------------------------------------------------------------------ DOM safety
function el(tag, cls, text) {
  const node = document.createElement(tag);
  if (cls) node.className = cls;
  if (text !== undefined && text !== null) node.textContent = String(text);
  return node;
}
function clear(node) { while (node.firstChild) node.removeChild(node.firstChild); }
// Write a value and pulse it once if it actually changed. On a projector, the
// pulse is what turns "the number is different now" into a visible event.
function setVal(node, text) {
  text = String(text);
  if (node.textContent === text) return;
  node.textContent = text;
  node.classList.remove("tick");
  void node.offsetWidth;               // restart the animation
  node.classList.add("tick");
}
function badge(outcome) {
  return el("span", `px-1.5 py-0.5 rounded text-[11px] font-bold badge-${outcome}`, outcome);
}

// ------------------------------------------------------------------ transport
async function api(path, options = {}) {
  const opts = { headers: { "Content-Type": "application/json" }, ...options };
  if (session) opts.headers["Authorization"] = `Bearer ${session.token}`;
  const r = await fetch(path, opts);
  if (r.status === 401) { showLogin("Your session expired. Sign in again."); throw new Error("unauthorized"); }
  if (!r.ok) {
    let detail;
    try { detail = (await r.json()).detail; } catch { detail = r.statusText; }
    const err = new Error(typeof detail === "string" ? detail : JSON.stringify(detail));
    err.status = r.status;
    throw err;
  }
  return r.status === 204 ? null : r.json();
}
function setError(message) {
  $("errorStrip").classList.toggle("hidden", !message);
  if (message) $("errorStripText").textContent = message;
}
function can(permission) { return session && session.permissions.includes(permission); }

// ------------------------------------------------------------------ theme
const THEME_KEY = "aegis-theme";
function currentTheme() { return document.documentElement.getAttribute("data-theme") || "dark"; }
function setTheme(theme, persist) {
  document.documentElement.setAttribute("data-theme", theme);
  if (persist) { try { localStorage.setItem(THEME_KEY, theme); } catch { /* private mode */ } }
  $("themeIconMoon").classList.toggle("hidden", theme === "light");
  $("themeIconSun").classList.toggle("hidden", theme !== "light");
  // Chart.js colors are inline JS, not CSS, so they need an explicit refresh.
  if (lastState) renderChart(lastState.agents);
}
$("themeToggle").onclick = () => setTheme(currentTheme() === "light" ? "dark" : "light", true);
setTheme(currentTheme(), false);
try {
  // Follow the OS theme live, but only until the operator picks one explicitly.
  matchMedia("(prefers-color-scheme: light)").addEventListener("change", (e) => {
    if (!localStorage.getItem(THEME_KEY)) setTheme(e.matches ? "light" : "dark", false);
  });
} catch { /* older browsers: the toggle button still works */ }

// ------------------------------------------------------------------ sign in
async function initLogin() {
  const personas = await (await fetch("/auth/personas")).json();
  const users = [["ops", "Fleet operator"], ["risk", "Risk and controls officer"],
                 ["approver", "Finance approver"], ["owner", "Agent owner"],
                 ["auditor", "Auditor"], ["admin", "Break-glass admin"]];
  const select = $("loginUser");
  clear(select);
  for (const [value, label] of users) {
    const option = el("option", null, label);
    option.value = value;
    select.appendChild(option);
  }
  select.value = "ops";
  void personas;
}
function showLogin(message) {
  session = null;
  $("loginOverlay").classList.remove("hidden");
  $("loginError").classList.toggle("hidden", !message);
  if (message) $("loginError").textContent = message;
}
$("loginForm").onsubmit = async (event) => {
  event.preventDefault();
  try {
    const r = await fetch("/auth/login", {
      method: "POST", headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ username: $("loginUser").value, password: $("loginPass").value }),
    });
    if (!r.ok) { showLogin("Wrong password for that operator."); return; }
    session = await r.json();
    $("loginOverlay").classList.add("hidden");
    $("loginPass").value = "";
    $("whoName").textContent = session.display_name;
    $("whoRole").textContent = session.role.replace(/_/g, " ");
    applyRoleGates();
    connectWS();
    await refresh();
    await loadPolicyAgents();
  } catch {
    showLogin("Could not reach the gateway.");
  }
};
$("logoutBtn").onclick = async () => {
  try { await api("/auth/logout", { method: "POST" }); } catch { /* already gone */ }
  location.reload();
};

// The default password for each demo persona, so the stage does not need notes.
const DEMO_PASSWORDS = { ops: "ops123", risk: "risk123", approver: "approve123",
                         owner: "owner123", auditor: "audit123", admin: "aegis123" };
$("loginUser").onchange = () => { $("loginPass").value = DEMO_PASSWORDS[$("loginUser").value] || ""; };

function applyRoleGates() {
  const gates = [
    ["estopBtn", "control.stop"], ["resumeBtn", "control.stop"],
    ["cfgSave", "config.write"], ["polSave", "policy.write"],
    ["polRollback", "policy.write"], ["polPropose", "policy.propose"],
    ["polSimulate", "policy.simulate"], ["tamperBtn", "demo.run"],
    ["resetBtn", "demo.run"], ["checkpointBtn", "audit.verify"],
    ["verifyBtn", "audit.verify"], ["exportJsonBtn", "audit.export"],
    ["exportCsvBtn", "audit.export"],
  ];
  for (const [id, permission] of gates) {
    const node = $(id);
    if (!node) continue;
    node.disabled = !can(permission);
    node.title = node.disabled ? `Your role (${session.role}) cannot do this` : "";
  }
  document.querySelectorAll(".scenarioBtn").forEach((b) => { b.disabled = !can("demo.run"); });
}

// ------------------------------------------------------------------ live feed
function feedRow(d) {
  const row = el("div", `feed-row o-${d.outcome} pl-3 py-1.5 flex items-center gap-2.5`);
  row.tabIndex = 0;
  row.appendChild(badge(d.outcome));
  row.appendChild(el("span", "text-zinc-300 w-40 truncate", d.agent_id));
  row.appendChild(el("span", "text-zinc-400 w-32 truncate mono text-[13px]", d.action));
  row.appendChild(el("span", "text-zinc-300 w-24 text-right mono text-[13px]",
                     d.amount ? money(d.amount_usd || d.amount) : "-"));
  row.appendChild(el("span", "text-zinc-500 flex-1 truncate", d.reason));
  row.appendChild(el("span", "text-zinc-600 mono text-xs",
                     `r${d.risk_score} · ${Number(d.latency_ms).toFixed(2)}ms`));
  if (d.seq) feedCache.set(d.seq, d);
  const open = () => openDrawer(d);
  row.onclick = open;
  row.onkeydown = (e) => { if (e.key === "Enter" || e.key === " ") { e.preventDefault(); open(); } };
  return row;
}
function pushFeed(d) {
  const feed = $("feed");
  feed.prepend(feedRow(d));
  while (feed.childElementCount > 200) feed.removeChild(feed.lastChild);
}

// -------------------------------------------------------------- backend writes
// The feed above says what was decided. This log says what each event
// physically changed in the database: a task queue insert, a worker claim, an
// audit chain append with its hash, a ledger posting with the balance it left.
// Segments are [text, cssColor|null]; outcome words keep the decision palette,
// everything else stays monochrome.
const OUTCOME_COLOR = { ALLOW: "var(--ok)", DENY: "var(--deny)", HOLD: "var(--hold)" };
const money2 = (n) => "$" + Number(n || 0).toLocaleString("en-US",
  { minimumFractionDigits: 2, maximumFractionDigits: 2 });
const pad4 = (n) => String(n ?? 0).padStart(4, "0");

function sysLog(table, segments) {
  $("syslogEmpty").classList.add("hidden");
  const row = el("div", "flex items-baseline gap-2.5");
  const t = el("span", "shrink-0", new Date().toLocaleTimeString("en-GB"));
  t.style.color = "var(--ink-3)";
  row.appendChild(t);
  const name = el("span", "w-24 shrink-0", table);
  name.style.color = "var(--ink-2)";
  row.appendChild(name);
  const body = el("span", "flex-1 min-w-0 break-words");
  for (const [text, color] of segments) {
    const seg = el("span", null, text + " ");
    seg.style.color = color || "var(--ink-3)";
    body.appendChild(seg);
  }
  row.appendChild(body);
  const host = $("syslog");
  host.prepend(row);
  while (host.childElementCount > 150) host.removeChild(host.lastChild);
}

function sysDecision(d) {
  const segments = [[`append seq ${pad4(d.seq)}`, "var(--ink-2)"],
                    [d.outcome, OUTCOME_COLOR[d.outcome]],
                    [`${d.agent_id} ${d.action}`, null]];
  if (d.hash) segments.push([`hash ${String(d.hash).slice(0, 10)}…`, null]);
  sysLog("audit_log", segments);

  for (const p of d.postings || []) {
    sysLog("ledger", [
      [`${p.debit} -> ${p.credit}`, "var(--ink-2)"],
      [money2(p.amount_usd), "var(--ink)"],
      [p.debit_balance === null || p.debit_balance === undefined
        ? "" : `· ${p.debit} now ${money2(p.debit_balance)}`, null],
    ]);
  }
  // The absence of a write is the product's point: a denial moves no money.
  if (d.outcome === "DENY" && Number(d.amount) > 0) {
    sysLog("ledger", [["no entry booked", "var(--ink-2)"],
                      ["· a DENY moves no money", null]]);
  }
}

function sysTask(t) {
  const id = `#${t.task_id}`;
  if (t.status === "pending") {
    sysLog("agent_tasks", [[`insert ${id} pending`, "var(--ink-2)"],
                           [`· ${t.stage} -> ${t.agent_id} queue`, null]]);
  } else if (t.status === "claimed") {
    sysLog("agent_tasks", [[`${id} claimed by ${t.claimed_by || t.agent_id}`, "var(--ink-2)"]]);
  } else {
    const color = t.status === "allowed" ? "var(--ok)"
      : t.status === "denied" || t.status === "error" ? "var(--deny)"
      : t.status === "held" ? "var(--hold)" : "var(--ink-2)";
    const segments = [[`${id} -> ${t.status}`, color]];
    if (t.decision_seq) segments.push([`· seq ${pad4(t.decision_seq)}`, null]);
    if (t.model) segments.push([`· ${t.model}`, null]);
    sysLog("agent_tasks", segments);
  }
}

const journeySeen = new Map();     // journey_id -> last status logged
function sysJourney(j) {
  const prev = journeySeen.get(j.journey_id);
  if (prev === j.status) return;   // stage pushes without a status change are noise
  journeySeen.set(j.journey_id, j.status);
  const color = j.status === "active" ? "var(--ok)"
    : j.status === "paused" ? "var(--hold)"
    : j.status === "declined" || j.status === "stopped" ? "var(--deny)" : "var(--ink-2)";
  if (prev === undefined) {
    sysLog("journeys", [[`insert ${j.journey_id}`, "var(--ink-2)"],
                        [`· ${j.applicant} · ${money(j.requested_line)} requested`, null]]);
  } else {
    sysLog("journeys", [[`update ${j.journey_id}`, "var(--ink-2)"],
                        [`${prev} -> `, null], [j.status, color]]);
  }
}

// ------------------------------------------------------------------ drawer
async function openDrawer(decision) {
  const drawer = $("drawer");
  $("drawerTitle").textContent = `${decision.outcome} · ${decision.action}`;
  $("drawerSub").textContent =
    `${decision.agent_id} · ${decision.amount ? money(decision.amount_usd || decision.amount) : "no value"}`
    + (decision.counterparty ? ` to ${decision.counterparty}` : "");

  const list = $("drawerChecks");
  clear(list);
  let checks = decision.checks;
  if (!checks && decision.seq) {
    try { checks = (await api(`/v1/decision/${decision.seq}`)).checks; } catch { checks = null; }
  }
  if (!checks || !checks.length) {
    list.appendChild(el("div", "text-sm", "No control trace stored for this record."));
  } else {
    checks.forEach((check, index) => {
      const wrap = el("div", "flex items-start gap-3 py-2 border-b", null);
      wrap.style.borderColor = "var(--line)";
      wrap.appendChild(el("span", "mono text-xs w-5 pt-0.5", String(index + 1)));
      const label = el("div", "flex-1");
      label.appendChild(el("div", "text-sm font-semibold", check.name));
      label.appendChild(el("div", "text-xs mt-0.5", check.detail));
      label.lastChild.style.color = "var(--ink-2)";
      wrap.appendChild(label);
      wrap.appendChild(el("span",
        `mono text-xs font-bold ${check.passed ? "text-emerald-400" : "text-red-400"}`,
        check.passed ? "PASS" : "FAIL"));
      list.appendChild(wrap);
    });
    const ran = checks.length;
    list.appendChild(el("div", "text-xs pt-3",
      `${ran} control${ran === 1 ? "" : "s"} ran, in order, before this decision. `
      + "Anything after the first failure never ran."));
    list.lastChild.style.color = "var(--ink-3)";
  }
  const meta = $("drawerMeta");
  clear(meta);
  const rows = [
    ["seq", decision.seq ?? "not recorded"],
    ["time", clock(decision.timestamp)],
    ["risk score", decision.risk_score],
    ["decision cost", `${Number(decision.latency_ms || 0).toFixed(3)} ms`],
    ["currency", `${decision.currency} (${money(decision.amount_usd || decision.amount)} normalized)`],
    ["reason", decision.reason],
  ];
  for (const [k, v] of rows) {
    const line = el("div", "flex gap-3");
    line.appendChild(el("span", "w-28", k));
    line.appendChild(el("span", "flex-1", String(v)));
    meta.appendChild(line);
  }
  drawer.classList.add("open");
  drawer.setAttribute("aria-hidden", "false");
}
$("drawerClose").onclick = () => {
  $("drawer").classList.remove("open");
  $("drawer").setAttribute("aria-hidden", "true");
};

// ------------------------------------------------------------ agent dossier
// Every other panel on this console is a view onto decisions and answers "was
// this action allowed, and why". This is the only view onto an actor, and it
// answers the question a bank has to settle separately: should this agent hold
// this authority, at this cost, given what stalls without it.
function adSection(title, note) {
  const wrap = el("div");
  wrap.appendChild(el("h3", "card-title", title));
  if (note) {
    const sub = el("div", "text-xs mt-1", note);
    sub.style.color = "var(--ink-3)";
    wrap.appendChild(sub);
  }
  return wrap;
}
function adRow(label, value, mono = true) {
  const line = el("div", "flex gap-3 text-sm py-1");
  const k = el("span", "w-40 shrink-0", label);
  k.style.color = "var(--ink-3)";
  line.appendChild(k);
  line.appendChild(el("span", `flex-1 ${mono ? "mono" : ""}`, value));
  return line;
}

async function openAgentDrawer(agentId) {
  const drawer = $("agentDrawer");
  const body = $("adBody");
  $("adTitle").textContent = agentId;
  $("adSub").textContent = "loading";
  clear(body);
  drawer.classList.add("open");
  drawer.setAttribute("aria-hidden", "false");

  let d;
  try {
    d = await api(`/admin/agent/${encodeURIComponent(agentId)}/dossier`);
  } catch (err) {
    body.appendChild(el("div", "text-sm", `Could not load the dossier: ${err.message}`));
    return;
  }

  $("adTitle").textContent = d.name || d.agent_id;
  $("adSub").textContent =
    `${d.agent_id} · policy v${d.policy_version} by ${d.policy_updated_by}`
    + (d.revoked ? " · REVOKED" : "");
  clear(body);
  if (d.description) {
    const desc = el("p", "text-sm leading-relaxed", d.description);
    desc.style.color = "var(--ink-2)";
    body.appendChild(desc);
  }

  // ---- 1. Authority: the grant diffed against every attempt observed.
  const auth = adSection("Authority",
    "Granted actions against what this agent has actually done. An unused grant "
    + "is a least-privilege finding, not a formatting detail.");
  const table = el("div", "mt-3");
  for (const row of d.authority.granted) {
    const line = el("div", "flex items-baseline gap-3 text-sm py-1.5 border-b");
    line.style.borderColor = "var(--line)";
    line.appendChild(el("span", "mono flex-1", row.action));
    const counts = el("span", "mono text-xs w-32 text-right",
                      `${row.allowed} of ${row.attempted}`);
    counts.style.color = "var(--ink-3)";
    line.appendChild(counts);
    const verdict = row.unused ? "never used"
                  : row.always_blocked ? "always blocked" : "in use";
    const tag = el("span", "text-xs w-28 text-right font-semibold", verdict);
    // Deliberately colorless. DESIGN.md reserves semantic color for decision
    // outcomes, and a governance finding is not a decision.
    tag.style.color = row.unused || row.always_blocked ? "var(--ink)" : "var(--ink-3)";
    line.appendChild(tag);
    table.appendChild(line);
  }
  auth.appendChild(table);
  const verdict = el("p", "text-sm mt-3 leading-relaxed", d.authority.verdict);
  verdict.style.color = "var(--ink-2)";
  auth.appendChild(verdict);
  if (d.sod_conflicts.length) {
    auth.appendChild(adRow("SoD blocked", d.sod_conflicts.join(", ")));
  }
  body.appendChild(auth);

  // ---- 2. Behaviour: which control is actually binding.
  const e = d.economics;
  const behaviour = adSection("Behaviour",
    "Measured on this gateway. Latency is Aegis enforcement overhead, not how "
    + "long the agent took to think.");
  const counts = el("div", "flex gap-6 mt-3");
  for (const [label, n] of [["ALLOW", e.allow], ["DENY", e.deny], ["HOLD", e.hold]]) {
    const cell = el("div");
    cell.appendChild(el("div", "mono text-2xl font-semibold", n));
    const cap = el("div", "text-xs mt-0.5", label);
    cap.style.color = "var(--ink-3)";
    cell.appendChild(cap);
    counts.appendChild(cell);
  }
  behaviour.appendChild(counts);
  behaviour.appendChild(adRow("enforcement p50 / p95",
    `${e.latency_ms.p50} ms / ${e.latency_ms.p95} ms  (n=${e.latency_ms.n})`));
  if (e.binding_controls.length) {
    behaviour.appendChild(adRow("binding controls",
      e.binding_controls.map((c) => `${c.control} x${c.count}`).join(" · ")));
  }
  behaviour.appendChild(adRow("daily spend",
    `${money(d.daily_spent)} of ${d.caps.daily ? money(d.caps.daily) : "no cap"}`));
  body.appendChild(behaviour);

  // ---- 3. Economics: modeled unit values, measured counts.
  const econ = adSection("Economics", e.basis);
  const grid = el("div", "grid grid-cols-3 gap-4 mt-3");
  const stat = (label, value) => {
    const cell = el("div");
    cell.appendChild(el("div", "mono text-xl font-semibold", value));
    const cap = el("div", "text-xs mt-0.5", label);
    cap.style.color = "var(--ink-3)";
    cell.appendChild(cap);
    return cell;
  };
  grid.appendChild(stat("value delivered", money(e.value_usd)));
  grid.appendChild(stat("cost incurred", "$" + e.cost_usd.toFixed(2)));
  grid.appendChild(stat("value blocked", money(e.blocked_usd)));
  econ.appendChild(grid);
  econ.appendChild(adRow("cost per success",
    e.cost_per_success_usd === null
      ? "no successful action yet"
      : "$" + e.cost_per_success_usd.toFixed(2)));
  econ.appendChild(adRow("share of fleet",
    `${(e.cost_share * 100).toFixed(1)}% of cost, ${(e.value_share * 100).toFixed(1)}% of value`));
  const modeled = el("p", "text-xs mt-3 leading-relaxed",
    "Modeled figures. Unit values are stated assumptions; the counts they "
    + "multiply are real decisions from the audit chain. Not a claim about "
    + "anyone's book.");
  modeled.style.color = "var(--ink-3)";
  econ.appendChild(modeled);
  body.appendChild(econ);

  // ---- 4. Blast radius: what revoking this agent strands.
  const br = d.blast_radius;
  const blast = adSection("Blast radius",
    "Computed from the journey's enforced prerequisite edges, not from a diagram.");
  const summary = el("p", "text-sm mt-3 leading-relaxed", br.summary);
  blast.appendChild(summary);
  if (br.owns.length) {
    blast.appendChild(adRow("owns", br.owns.map((s) => s.label).join(", "), false));
  }
  if (br.stalls.length) {
    blast.appendChild(adRow("stalls downstream",
      br.stalls.map((s) => `${s.label} (${s.agent})`).join(", "), false));
  }
  for (const a of br.applicants) {
    blast.appendChild(adRow(a.applicant, `stops at ${a.blocked_on[0]}`, false));
  }
  body.appendChild(blast);

  // ---- Recent decisions, as a way back into the trace drawer.
  if (d.recent_decisions.length) {
    const recent = adSection("Recent decisions", "click a row for its control trace");
    const list = el("div", "mt-3");
    for (const r of d.recent_decisions) {
      const row = el("button",
        "w-full flex items-center gap-3 text-left text-sm py-1.5 border-b hover:opacity-70");
      row.style.borderColor = "var(--line)";
      row.appendChild(badge(r.outcome));
      row.appendChild(el("span", "mono flex-1 truncate", r.action));
      const t = el("span", "mono text-xs", clock(r.timestamp));
      t.style.color = "var(--ink-3)";
      row.appendChild(t);
      row.onclick = () => openDrawer(r);
      list.appendChild(row);
    }
    recent.appendChild(list);
    body.appendChild(recent);
  }
}
$("adClose").onclick = () => {
  $("agentDrawer").classList.remove("open");
  $("agentDrawer").setAttribute("aria-hidden", "true");
};
document.addEventListener("keydown", (e) => {
  if (e.key !== "Escape") return;
  $("drawerClose").onclick();
  $("adClose").onclick();
});

// ------------------------------------------------------------------ websocket
function connectWS() {
  const proto = location.protocol === "https:" ? "wss" : "ws";
  const ws = new WebSocket(`${proto}://${location.host}/ws?token=${encodeURIComponent(session.token)}`);
  ws.onopen = () => setLive(true);
  ws.onclose = () => { setLive(false); if (session) setTimeout(connectWS, 1200); };
  ws.onmessage = (e) => {
    const msg = JSON.parse(e.data);
    if (msg.type === "decision") { pushFeed(msg.data); sysDecision(msg.data); }
    if (msg.type === "task") sysTask(msg.data);
    if (msg.type === "journey") sysJourney(msg.data);
    if (msg.type === "reset") {
      clear($("syslog"));
      $("syslogEmpty").classList.remove("hidden");
      journeySeen.clear();
    }
    if (msg.type === "demo") $("demoNote").textContent = msg.data.note;
    if (msg.type === "demo_complete") {
      $("demoNote").textContent = msg.data.note || `${msg.data.scenario} complete`;
      refresh();
    }
    if (["control", "policy_updated", "config_updated", "incidents", "intervention", "reset"].includes(msg.type)) refresh();
  };
}
function setLive(on) {
  $("liveDot").firstElementChild.className = `w-2 h-2 rounded-full ${on ? "bg-emerald-400" : "bg-zinc-500"}`;
  $("liveTxt").textContent = on ? "live" : "reconnecting";
}

// ------------------------------------------------------------------ state
async function refresh() {
  if (!session) return;
  let s;
  try {
    s = await api("/admin/state");
    setError("");
  } catch (err) {
    // A silent `catch { return; }` used to freeze every number on screen with no
    // indication that the console had stopped listening.
    setError(`Cannot reach the gateway: ${err.message}. Numbers below are stale.`);
    return;
  }
  lastState = s;

  // The scripted-rehearsal bar exists only when the server runs in demo mode.
  $("demoBar").classList.toggle("hidden", !(s.config && s.config.demo_mode));

  // The footer states the store this instance is actually on, not a claim.
  if (s.runtime && s.runtime.db) {
    $("footDb").textContent = s.runtime.db === "postgres"
      ? "hash-chained audit on Postgres (Supabase)"
      : "hash-chained audit on SQLite (dev), Postgres in prod";
  }

  setVal($("kAllow"), s.counts.ALLOW ?? 0);
  setVal($("kDeny"), s.counts.DENY ?? 0);
  setVal($("kHold"), s.counts.HOLD ?? 0);

  const fleet = s.spend.fleet_daily, cap = s.spend.fleet_cap;
  setVal($("kFleet"), money(fleet));
  $("fleetBar").style.width = Math.min(100, (fleet / cap) * 100) + "%";
  $("fleetCapTxt").textContent = `of ${money(cap)} fleet cap (${((fleet / cap) * 100).toFixed(1)}%)`;

  const halted = s.control.halted;
  $("haltBanner").classList.toggle("hidden", !halted);
  $("resumeBtn").classList.toggle("hidden", !halted || !can("control.stop"));
  document.querySelector("header").classList.toggle("glow-red", halted);
  if (halted) {
    $("haltBannerText").textContent =
      `FLEET EMERGENCY-STOPPED by ${s.control.halted_by || "operator"}: ${s.control.halt_reason || "no reason given"}`;
  }

  renderAgents(s.agents);
  renderEconomics(s.economics, s.economic_flags);
  renderPending(s.pending, s.server_time);
  renderIncidents(s.incidents);
  renderAccounts(s.accounts);
  renderChart(s.agents);

  if (document.activeElement.id !== "cfgFleet") $("cfgFleet").value = s.config.fleet_daily_cap;
  if (document.activeElement.id !== "cfgRisk") $("cfgRisk").value = s.config.risk_threshold;
  if (document.activeElement.id !== "cfgTtl") $("cfgTtl").value = s.config.hold_ttl_seconds;
  if (document.activeElement.id !== "cfgBurst") $("cfgBurst").value = s.config.deny_burst_threshold;
  if (document.activeElement.id !== "cfgHitl") $("cfgHitl").checked = s.config.hitl_enabled;

  loadAudit();
}

function renderAgents(agents) {
  const host = $("agents");
  clear(host);
  for (const a of agents) {
    const cap = a.caps.daily || 0;
    const pct = cap ? Math.min(100, (a.daily_spent / cap) * 100) : 0;
    const barColor = pct > 90 ? "bg-red-500" : pct > 70 ? "bg-amber-500" : "bg-[#8b93a1]";
    const card = el("div", "agent-card border border-[#232935] bg-[#171c25] rounded-xl p-4 "
                    + (a.revoked ? "opacity-60" : ""));
    // The card is the way into the dossier. It is a button in every respect
    // except the tag, so it gets the role and the keyboard handling too.
    card.tabIndex = 0;
    card.setAttribute("role", "button");
    card.setAttribute("aria-label", `Open the dossier for ${a.name}`);
    card.onclick = (e) => {
      // The revoke control lives inside the card and is not a way in.
      if (e.target.closest("button")) return;
      openAgentDrawer(a.agent_id);
    };
    card.onkeydown = (e) => {
      if (e.key === "Enter" || e.key === " ") { e.preventDefault(); openAgentDrawer(a.agent_id); }
    };

    const head = el("div", "flex items-center justify-between");
    const title = el("div", "font-semibold text-[15px]", a.name);
    if (a.revoked) {
      const tag = el("span", "text-[11px] px-1.5 py-0.5 rounded bg-red-900 text-red-300 ml-1.5", "REVOKED");
      title.appendChild(tag);
    }
    head.appendChild(title);
    const button = el("button",
      `btn text-xs font-semibold px-2.5 py-1 rounded-md text-white ${a.revoked ? "bg-emerald-700 hover:bg-emerald-600" : "bg-red-800 hover:bg-red-700"}`,
      a.revoked ? "Restore" : "Revoke");
    button.disabled = !can("control.revoke");
    button.onclick = async () => {
      if (a.revoked) return act(`/admin/agent/${encodeURIComponent(a.agent_id)}/restore`, { reason: "" });
      // Name the consequence before the operator commits to it. Revocation is
      // the second most destructive control in the product and used to be a red
      // button with no statement of what it strands.
      let radius = "";
      try {
        const d = await api(`/admin/agent/${encodeURIComponent(a.agent_id)}/dossier`);
        radius = " " + d.blast_radius.summary;
      } catch { /* the confirmation still stands without it */ }
      confirmThen({
        title: `Revoke ${a.name}?`,
        body: "Every action by this agent is denied on the next request, including any payment already held for approval."
              + radius,
        onConfirm: (reason) => act(`/admin/agent/${encodeURIComponent(a.agent_id)}/revoke`, { reason }),
      });
    };
    head.appendChild(button);
    card.appendChild(head);

    const actions = el("div", "text-xs text-zinc-500 mt-1 mb-2",
      a.actions.join(", ") + (a.sod_conflicts.length ? ` · SoD blocked: ${a.sod_conflicts.join(", ")}` : ""));
    card.appendChild(actions);

    if (a.revoked && a.revoke_reason) {
      card.appendChild(el("div", "text-xs text-red-400 mb-2", a.revoke_reason));
    }

    if (cap) {
      const track = el("div", "w-full h-1.5 bg-[#232935] rounded");
      const fill = el("div", `h-1.5 ${barColor} rounded`);
      fill.style.width = pct + "%";
      track.appendChild(fill);
      card.appendChild(track);
      card.appendChild(el("div", "text-xs text-zinc-500 mt-1.5 mono",
                          `${money(a.daily_spent)} / ${money(cap)} daily`));
    } else {
      card.appendChild(el("div", "text-xs text-zinc-600 mt-1.5", "no spend cap (utility agent)"));
    }

    const mccCaps = a.caps.per_mcc || {};
    const mccNames = Object.keys(mccCaps);
    if (mccNames.length) {
      const line = mccNames
        .map((m) => `${m} ${money(a.mcc_spent?.[m] || 0)}/${money(mccCaps[m])}`)
        .join(" · ");
      card.appendChild(el("div", "text-xs text-zinc-600 mt-1.5 mono", line));
    }
    host.appendChild(card);
  }
}

function renderEconomics(totals, flags) {
  const host = $("econTotals");
  clear(host);
  if (!totals) return;
  const cells = [
    ["value delivered", money(totals.value_usd)],
    ["cost incurred", "$" + Number(totals.cost_usd || 0).toFixed(2)],
    // The only number in the product that argues against tightening a control.
    // Governance that can only tighten is a tax nobody can measure.
    ["value blocked", money(totals.blocked_usd)],
    ["net", money(totals.net_usd)],
  ];
  for (const [label, value] of cells) {
    const cell = el("div");
    cell.appendChild(el("div", "mono text-2xl font-semibold", value));
    const cap = el("div", "text-xs mt-0.5", label);
    cap.style.color = "var(--ink-3)";
    cell.appendChild(cap);
    host.appendChild(cell);
  }

  const flagHost = $("econFlags");
  clear(flagHost);
  if (!flags || !flags.length) {
    const quiet = el("div", "text-sm",
      "No agent is over-blocked or under-earning right now. Modeled unit values "
      + "against real decision counts; open an agent for the assumption behind its number.");
    quiet.style.color = "var(--ink-3)";
    flagHost.appendChild(quiet);
    return;
  }
  for (const f of flags) {
    // A governance alert is not a security incident and must not borrow the
    // incident palette. It gets a rule and weight, not color.
    const row = el("button", "w-full text-left pl-4 py-2 border-l-2 hover:opacity-80");
    row.style.borderColor = "var(--ink-2)";
    const head = el("div", "flex items-baseline gap-2");
    head.appendChild(el("span", "text-sm font-semibold", f.headline));
    const who = el("span", "text-xs mono", f.agent_name);
    who.style.color = "var(--ink-3)";
    head.appendChild(who);
    row.appendChild(head);
    const detail = el("div", "text-xs mt-1 leading-relaxed", f.detail + " " + f.remedy);
    detail.style.color = "var(--ink-2)";
    row.appendChild(detail);
    row.onclick = () => openAgentDrawer(f.agent_id);
    flagHost.appendChild(row);
  }
}

function renderPending(pending, serverTime) {
  const host = $("pending");
  clear(host);
  if (!pending.length) {
    const empty = el("div", "text-sm", "Nothing awaiting approval. Held actions appear here with the reason they were held.");
    empty.style.color = "var(--ink-3)";
    host.appendChild(empty);
    return;
  }
  for (const p of pending) {
    const r = p.req;
    const escalated = p.status === "escalated";
    const card = el("div",
      `border rounded-lg p-3 flex items-center justify-between gap-3 ${escalated ? "border-red-800/60 bg-red-950/20" : "border-amber-800/50 bg-amber-950/20"}`);

    const left = el("div", "text-sm");
    left.appendChild(el("span", "badge-HOLD px-1.5 py-0.5 rounded text-xs font-bold", `risk ${p.risk}`));
    if (escalated) left.appendChild(el("span", "ml-2 text-xs font-bold text-red-400", "ESCALATED"));
    left.appendChild(el("span", "mono ml-2 text-[13px]", r.agent_id));
    left.appendChild(el("span", "text-zinc-400", ` · ${r.action} · `));
    left.appendChild(el("span", "mono text-[13px]", money(r.amount)));
    left.appendChild(el("span", "text-zinc-400", ` to ${r.counterparty || "-"}`));
    const remaining = Math.max(0, Math.round(p.expires_at - (serverTime || Date.now() / 1000)));
    const why = (p.factors || []).map((f) => f.name).join(", ");
    left.appendChild(el("div", "text-xs text-zinc-500 mt-1",
                        `${why || "no risk factors"} · auto-denies in ${remaining}s`));
    card.appendChild(left);

    const buttons = el("div", "flex gap-2");
    const approve = el("button", "btn text-xs font-semibold px-2.5 py-1.5 rounded-md text-white bg-emerald-700 hover:bg-emerald-600", "Approve");
    const reject = el("button", "btn text-xs font-semibold px-2.5 py-1.5 rounded-md text-white bg-red-800 hover:bg-red-700", "Reject");
    approve.disabled = reject.disabled = !can("approval.decide");
    if (approve.disabled) approve.title = reject.title = `Your role (${session.role}) cannot release payments`;
    approve.onclick = () => act(`/admin/pending/${p.seq}/approve`);
    reject.onclick = () => act(`/admin/pending/${p.seq}/reject`);
    buttons.appendChild(approve);
    buttons.appendChild(reject);
    card.appendChild(buttons);
    host.appendChild(card);
  }
}

function renderIncidents(incidents) {
  const section = $("incidentSection");
  section.classList.toggle("hidden", !incidents.length);
  const host = $("incidents");
  clear(host);
  for (const inc of incidents) {
    const card = el("div", "border border-red-900/60 rounded-lg p-3 flex items-center justify-between gap-3");
    const left = el("div");
    left.appendChild(el("div", "font-semibold text-sm",
                        `#${inc.id} ${inc.kind.replace(/_/g, " ")} · ${inc.agent_id}`));
    left.appendChild(el("div", "text-xs text-zinc-400 mt-0.5",
                        inc.detail + (inc.auto_quarantined ? " · agent auto-quarantined" : "")));
    left.appendChild(el("div", "text-xs mono text-zinc-600 mt-0.5", clock(inc.opened_at)));
    card.appendChild(left);
    const buttons = el("div", "flex gap-2");
    for (const [label, path] of [["Acknowledge", "acknowledge"], ["Close", "close"]]) {
      const b = el("button", "btn btn-ghost text-xs px-2.5 py-1.5", label);
      b.disabled = !can("incident.manage");
      b.onclick = () => act(`/admin/incidents/${inc.id}/${path}`);
      buttons.appendChild(b);
    }
    card.appendChild(buttons);
    host.appendChild(card);
  }
}

const prevBalances = new Map();  // account id -> last rendered balance
function renderAccounts(accounts) {
  const host = $("accounts");
  clear(host);
  const internal = accounts.filter((a) => a.kind === "internal");
  const external = accounts.filter((a) => a.kind !== "internal").slice(0, 6);
  for (const a of internal.concat(external)) {
    const row = el("div", "flex items-center justify-between");
    const name = el("span", a.kind === "internal" ? "text-zinc-300" : "text-zinc-500", a.name);
    row.appendChild(name);
    const amount = el("span", "mono text-[13px] px-1", money(a.balance));
    // The rows are rebuilt every poll, so "changed" is tracked across renders.
    const before = prevBalances.get(a.id);
    if (before !== undefined && before !== a.balance) amount.classList.add("tick");
    prevBalances.set(a.id, a.balance);
    row.appendChild(amount);
    host.appendChild(row);
  }
  if (!accounts.length) {
    const empty = el("div", "text-sm", "No accounts yet.");
    empty.style.color = "var(--ink-3)";
    host.appendChild(empty);
  }
}

function chartTheme() {
  // Chart.js colors are plain JS strings, not CSS, so the current theme's
  // custom properties are read fresh on every render rather than baked in once.
  const css = getComputedStyle(document.documentElement);
  const v = (name) => css.getPropertyValue(name).trim();
  return { track: v("--track"), grid: v("--chart-grid"), tick: v("--chart-tick"),
           tickX: v("--chart-tick-x"), legend: v("--chart-legend") };
}
function renderChart(agents) {
  const spend = agents.filter((a) => a.caps.daily);
  const labels = spend.map((a) => a.agent_id.replace("-agent", ""));
  const used = spend.map((a) => a.daily_spent);
  const caps = spend.map((a) => a.caps.daily);
  const t = chartTheme();
  if (!spendChart) {
    spendChart = new Chart($("spendChart"), {
      type: "bar",
      data: { labels, datasets: [
        { label: "spent", data: used, backgroundColor: "#E8590C" },
        { label: "daily cap", data: caps, backgroundColor: t.track }] },
      options: { responsive: true, animation: false,
        scales: { y: { ticks: { color: t.tick, font: { family: "IBM Plex Mono" } }, grid: { color: t.grid } },
                  x: { ticks: { color: t.tickX, font: { family: "IBM Plex Mono" } }, grid: { display: false } } },
        plugins: { legend: { labels: { color: t.legend, font: { family: "Instrument Sans" } } } } },
    });
  } else {
    spendChart.data.labels = labels;
    spendChart.data.datasets[0].data = used;
    spendChart.data.datasets[1].data = caps;
    spendChart.data.datasets[1].backgroundColor = t.track;
    spendChart.options.scales.y.ticks.color = t.tick;
    spendChart.options.scales.y.grid.color = t.grid;
    spendChart.options.scales.x.ticks.color = t.tickX;
    spendChart.options.plugins.legend.labels.color = t.legend;
    spendChart.update("none");
  }
}

// ------------------------------------------------------------------ audit
let tamperedSeq = null;
async function loadAudit() {
  let records;
  const filter = $("auditFilter").value;
  try {
    records = await api(`/audit?limit=14${filter ? `&event_type=${encodeURIComponent(filter)}` : ""}`);
  } catch { return; }
  const body = $("auditBody");
  clear(body);
  $("auditEmpty").classList.toggle("hidden", records.length > 0);
  for (const r of records) {
    const tr = el("tr", "border-t border-[#232935]" + (r.seq === tamperedSeq ? " row-tamper" : ""));
    tr.style.cursor = "pointer";
    const cells = [
      ["py-1.5 pr-3 text-zinc-500", r.seq],
      ["pr-3 text-zinc-300", `${r.actor_type}:${r.actor_id}`],
      ["pr-3 text-zinc-500", r.event_type],
      ["pr-3 text-zinc-400", r.agent_id || "-"],
      ["pr-3 text-zinc-400", r.action],
      ["pr-3 text-zinc-300", r.amount ? money(r.amount_usd || r.amount) : "-"],
    ];
    for (const [cls, value] of cells) tr.appendChild(el("td", cls, value));
    const outcomeCell = el("td", "pr-3");
    outcomeCell.appendChild(badge(r.outcome));
    tr.appendChild(outcomeCell);
    tr.appendChild(el("td", "pr-3 text-zinc-600", `${String(r.hash).slice(0, 12)}...`));
    tr.onclick = () => openDrawer(feedCache.get(r.seq) || r);
    body.appendChild(tr);
  }
}
$("auditFilter").onchange = loadAudit;

$("verifyBtn").onclick = async () => {
  const r = await api("/audit/verify");
  const node = $("verifyResult");
  clear(node);
  const span = el("span", r.ok ? "text-emerald-400" : "text-red-400",
    r.ok ? `Integrity verified. ${r.detail}` : `TAMPER DETECTED. ${r.detail}`);
  node.appendChild(span);
};
$("checkpointBtn").onclick = async () => {
  const cp = await api("/audit/checkpoint", { method: "POST" });
  const node = $("verifyResult");
  clear(node);
  node.appendChild(el("span", "text-zinc-300",
    `Chain checkpointed at seq ${cp.seq}, root ${String(cp.root_hash).slice(0, 16)}...`));
};
$("tamperBtn").onclick = async () => {
  const r = await api("/admin/audit/tamper", { method: "POST" });
  tamperedSeq = r.tampered_seq;
  const node = $("verifyResult");
  clear(node);
  node.appendChild(el("span", "text-zinc-400",
    `A stored record was altered by a simulated attacker (seq ${r.tampered_seq}, highlighted below). Click Verify integrity.`));
  loadAudit();
};
function download(path) {
  const a = document.createElement("a");
  a.href = path;
  a.download = "";
  document.body.appendChild(a);
  a.click();
  a.remove();
}
$("exportJsonBtn").onclick = () => download("/audit/export?format=json");
$("exportCsvBtn").onclick = () => download("/audit/export?format=csv");

// ------------------------------------------------------------------ controls
async function act(path, body) {
  try {
    await api(path, { method: "POST", body: JSON.stringify(body || {}) });
    setError("");
  } catch (err) {
    setError(err.message);
  }
  refresh();
}

function confirmThen({ title, body, onConfirm, needsReason = true }) {
  const modal = $("confirmModal");
  $("confirmTitle").textContent = title;
  $("confirmBody").textContent = body;
  $("confirmReason").value = "";
  $("confirmReason").parentElement.classList.toggle("hidden", !needsReason);
  modal.classList.remove("hidden");
  $("confirmReason").focus();
  const close = () => { modal.classList.add("hidden"); $("confirmOk").onclick = null; };
  $("confirmCancel").onclick = close;
  $("confirmOk").onclick = () => {
    const reason = $("confirmReason").value.trim();
    if (needsReason && !reason) { $("confirmReason").focus(); return; }
    close();
    onConfirm(reason);
  };
}

$("estopBtn").onclick = () => confirmThen({
  title: "Emergency stop the entire fleet?",
  body: "Every agent action is denied on the next request, including any payment already held for approval. The reason is written to the audit chain.",
  onConfirm: async (reason) => {
    const t0 = performance.now();
    try {
      const r = await api("/admin/emergency-stop", { method: "POST", body: JSON.stringify({ reason }) });
      const roundTrip = (performance.now() - t0).toFixed(1);
      $("haltLatency").textContent = `halted · server flip ${r.flip_latency_ms}ms · round trip ${roundTrip}ms`;
    } catch (err) { setError(err.message); }
    refresh();
  },
});
$("resumeBtn").onclick = () => confirmThen({
  title: "Resume the fleet?",
  body: "Agents can act again from the next request onward.",
  onConfirm: async (reason) => {
    $("haltLatency").textContent = "";
    await act("/admin/resume", { reason });
  },
});
$("cfgSave").onclick = async () => {
  const config = { ...(lastState ? lastState.config : {}) };
  config.fleet_daily_cap = Number($("cfgFleet").value);
  config.risk_threshold = Number($("cfgRisk").value);
  config.hold_ttl_seconds = Number($("cfgTtl").value);
  config.deny_burst_threshold = Number($("cfgBurst").value);
  config.hitl_enabled = $("cfgHitl").checked;
  try {
    await api("/admin/config", { method: "PUT", body: JSON.stringify(config) });
    setError("");
  } catch (err) { setError(err.message); }
  refresh();
};

// ------------------------------------------------------------ live traffic
// Start a real application from the console, so an operator can drive genuine
// fleet traffic without a second device. This is the same unauthenticated
// customer endpoint the /journey screen uses: no scripted scenario.
const APPLICANTS = ["Maya Chandra", "Devin Alvarez", "Priya Kapoor",
                    "Sam Whitfield", "Noor Haddad", "Leo Fontaine"];
$("startAppBtn").onclick = async () => {
  const applicant = APPLICANTS[Math.floor(Math.random() * APPLICANTS.length)];
  $("demoNote").textContent = `starting application for ${applicant}`;
  try {
    const r = await fetch("/v1/journey/start", {
      method: "POST", headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ applicant, product: "Platinum Card", requested_line: 18000 }),
    });
    if (!r.ok) throw new Error(`HTTP ${r.status}`);
    setError("");
  } catch (err) { setError(`Could not start an application: ${err.message}`); }
};

// ------------------------------------------------------------------ demo
document.querySelectorAll(".scenarioBtn").forEach((button) => {
  button.onclick = async () => {
    $("demoNote").textContent = "starting";
    await act("/admin/demo/run", { scenario: button.dataset.scenario });
  };
});
$("resetBtn").onclick = () => confirmThen({
  title: "Reset the demo state?",
  body: "Decisions, spend, holds, incidents, balances and the audit chain are cleared. Agents, tokens and policies are kept.",
  needsReason: false,
  onConfirm: async () => {
    feedCache.clear();
    tamperedSeq = null;
    clear($("feed"));
    clear($("verifyResult"));
    $("demoNote").textContent = "";
    await act("/admin/demo/reset");
  },
});

// ------------------------------------------------------------------ policy editor
async function loadPolicyAgents() {
  if (!lastState) return;
  const select = $("polAgent");
  const previous = select.value;
  clear(select);
  for (const a of lastState.agents) {
    const option = el("option", null, a.agent_id);
    option.value = a.agent_id;
    select.appendChild(option);
  }
  select.value = previous || lastState.agents[0]?.agent_id || "";
  await loadPolicy();
}
async function loadPolicy() {
  const agent = $("polAgent").value;
  if (!agent) return;
  try {
    const policy = await api(`/admin/policy/${encodeURIComponent(agent)}`);
    $("polBody").value = JSON.stringify(policy, null, 2);
    const versions = await api(`/admin/policy/${encodeURIComponent(agent)}/versions`);
    const select = $("polVersion");
    clear(select);
    for (const v of versions.versions) {
      const option = el("option", null,
        `v${v.version} by ${v.created_by}${v.version === versions.active_version ? " (active)" : ""}`);
      option.value = v.version;
      select.appendChild(option);
    }
    select.value = versions.active_version;
  } catch (err) { setError(err.message); }
}
$("polAgent").onchange = loadPolicy;

function policyFromEditor() {
  try { return JSON.parse($("polBody").value); }
  catch { showPolicyResult("That is not valid JSON.", true); return null; }
}
function showPolicyResult(text, isError) {
  const node = $("polResult");
  clear(node);
  node.appendChild(el("div", isError ? "text-red-400" : "text-zinc-300", text));
}
$("polSave").onclick = async () => {
  const policy = policyFromEditor();
  if (!policy) return;
  try {
    const r = await api(`/admin/policy/${encodeURIComponent($("polAgent").value)}`,
                        { method: "PUT", body: JSON.stringify(policy) });
    showPolicyResult(`Activated as v${r.policy.version}. The change is in the audit chain.`, false);
    loadPolicy();
    refresh();
  } catch (err) { showPolicyResult(`Rejected: ${err.message}`, true); }
};
$("polPropose").onclick = async () => {
  const policy = policyFromEditor();
  if (!policy) return;
  try {
    const r = await api(`/admin/policy/${encodeURIComponent($("polAgent").value)}/propose`,
                        { method: "POST", body: JSON.stringify(policy) });
    showPolicyResult(`Proposed as v${r.proposed_version}. ${r.note}`, false);
    loadPolicy();
  } catch (err) { showPolicyResult(`Rejected: ${err.message}`, true); }
};
$("polRollback").onclick = async () => {
  const version = $("polVersion").value;
  try {
    await api(`/admin/policy/${encodeURIComponent($("polAgent").value)}/rollback/${version}`,
              { method: "POST" });
    showPolicyResult(`Rolled back to v${version}.`, false);
    loadPolicy();
    refresh();
  } catch (err) { showPolicyResult(`Rejected: ${err.message}`, true); }
};
$("polSimulate").onclick = async () => {
  const policy = policyFromEditor();
  if (!policy) return;
  showPolicyResult("Replaying recorded traffic against this candidate...", false);
  try {
    const sim = await api(`/admin/policy/${encodeURIComponent($("polAgent").value)}/simulate`,
                          { method: "POST", body: JSON.stringify(policy) });
    const node = $("polResult");
    clear(node);
    node.appendChild(el("div", "font-semibold", sim.summary));
    const counts = el("div", "text-xs mono mt-2");
    counts.style.color = "var(--ink-2)";
    counts.textContent = Object.entries(sim.transitions)
      .map(([k, v]) => `${k.replace("->", " becomes ")}: ${v}`).join(" · ") || "no recorded traffic in the window";
    node.appendChild(counts);
    for (const ex of sim.examples.slice(0, 5)) {
      const line = el("div", "text-xs mono mt-1");
      line.style.color = "var(--ink-3)";
      line.textContent = `seq ${ex.seq} · ${money(ex.amount_usd)} to ${ex.counterparty || "-"} · would ${ex.would_be}: ${ex.reason}`;
      node.appendChild(line);
    }
    for (const caveat of sim.caveats) {
      const line = el("div", "text-xs mt-2");
      line.style.color = "var(--ink-3)";
      line.textContent = caveat;
      node.appendChild(line);
    }
  } catch (err) { showPolicyResult(`Simulation failed: ${err.message}`, true); }
};

// ------------------------------------------------------------------ boot
initLogin();
showLogin("");
$("loginPass").value = DEMO_PASSWORDS.ops;
setInterval(() => { if (session) refresh(); }, 1000);
