// Aegis operator console.
// WebSocket drives the instant live feed; a 1s poll of /admin/state drives
// gauges, agent cards, the HOLD queue and control status (belt-and-braces).

const $ = (id) => document.getElementById(id);
const money = (n) => "$" + Math.round(n).toLocaleString();
let spendChart;

// ---------------------------------------------------------------- live feed
function feedRow(d) {
  const div = document.createElement("div");
  div.className = `feed-row o-${d.outcome} pl-3 py-1.5 flex items-center gap-2.5`;
  const amt = d.amount ? money(d.amount) : "—";
  div.innerHTML = `
    <span class="px-1.5 py-0.5 rounded text-[11px] font-bold badge-${d.outcome}">${d.outcome}</span>
    <span class="text-zinc-300 w-40 truncate">${d.agent_id}</span>
    <span class="text-zinc-400 w-32 truncate mono text-[13px]">${d.action}</span>
    <span class="text-zinc-300 w-20 text-right mono text-[13px]">${amt}</span>
    <span class="text-zinc-500 flex-1 truncate">${d.reason}</span>
    <span class="text-zinc-600 mono text-xs">r${d.risk_score} · ${Number(d.latency_ms).toFixed(2)}ms</span>`;
  return div;
}
function pushFeed(d) {
  const feed = $("feed");
  feed.prepend(feedRow(d));
  while (feed.childElementCount > 200) feed.removeChild(feed.lastChild);
}

// ---------------------------------------------------------------- ws
function connectWS() {
  const proto = location.protocol === "https:" ? "wss" : "ws";
  const ws = new WebSocket(`${proto}://${location.host}/ws`);
  ws.onopen = () => setLive(true);
  ws.onclose = () => { setLive(false); setTimeout(connectWS, 1200); };
  ws.onmessage = (e) => {
    const msg = JSON.parse(e.data);
    if (msg.type === "decision") pushFeed(msg.data);
    if (msg.type === "control" || msg.type === "policy_updated" || msg.type === "config_updated") refresh();
  };
}
function setLive(on) {
  $("liveDot").firstElementChild.className = `w-2 h-2 rounded-full ${on ? "bg-emerald-400" : "bg-zinc-500"}`;
  $("liveTxt").textContent = on ? "live" : "reconnecting…";
}

// ---------------------------------------------------------------- render state
async function refresh() {
  let s;
  try { s = await (await fetch("/admin/state")).json(); } catch { return; }

  $("kAllow").textContent = s.counts.ALLOW ?? 0;
  $("kDeny").textContent = s.counts.DENY ?? 0;
  $("kHold").textContent = s.counts.HOLD ?? 0;

  const fleet = s.spend.fleet_daily, cap = s.spend.fleet_cap;
  $("kFleet").textContent = money(fleet);
  $("fleetBar").style.width = Math.min(100, (fleet / cap) * 100) + "%";
  $("fleetCapTxt").textContent = `of ${money(cap)} fleet cap (${((fleet / cap) * 100).toFixed(1)}%)`;

  // halt state
  const halted = s.control.halted;
  $("haltBanner").classList.toggle("hidden", !halted);
  $("resumeBtn").classList.toggle("hidden", !halted);
  document.querySelector("header").classList.toggle("glow-red", halted);

  renderAgents(s.agents);
  renderPending(s.pending);
  renderChart(s.agents);

  // config inputs (only if not focused, so typing isn't clobbered)
  if (document.activeElement.id !== "cfgFleet") $("cfgFleet").value = s.config.fleet_daily_cap;
  if (document.activeElement.id !== "cfgRisk") $("cfgRisk").value = s.config.risk_threshold;
  if (document.activeElement.id !== "cfgHitl") $("cfgHitl").checked = s.config.hitl_enabled;

  loadAudit();
}

function renderAgents(agents) {
  const el = $("agents");
  el.innerHTML = "";
  for (const a of agents) {
    const cap = a.caps.daily || 0;
    const pct = cap ? Math.min(100, (a.daily_spent / cap) * 100) : 0;
    const barColor = pct > 90 ? "bg-red-500" : pct > 70 ? "bg-amber-500" : "bg-[#8b93a1]";
    const div = document.createElement("div");
    div.className = "border border-[#232935] bg-[#171c25] rounded-xl p-4 " + (a.revoked ? "opacity-60" : "");
    div.innerHTML = `
      <div class="flex items-center justify-between">
        <div class="font-semibold text-[15px]">${a.name}
          ${a.revoked ? '<span class="text-[11px] px-1.5 py-0.5 rounded bg-red-900 text-red-300 ml-1.5">REVOKED</span>' : ""}
        </div>
        <button data-agent="${a.agent_id}" data-revoked="${a.revoked}"
          class="revokeBtn text-xs font-semibold px-2.5 py-1 rounded-md ${a.revoked ? "bg-emerald-700 hover:bg-emerald-600" : "bg-red-800 hover:bg-red-700"}">
          ${a.revoked ? "Restore" : "Revoke"}</button>
      </div>
      <div class="text-xs text-zinc-500 mt-1 mb-2">${a.actions.join(", ")}${a.sod_conflicts.length ? " · ⛔ SoD: " + a.sod_conflicts.join(",") : ""}</div>
      ${cap ? `<div class="w-full h-1.5 bg-[#232935] rounded"><div class="h-1.5 ${barColor} rounded" style="width:${pct}%"></div></div>
      <div class="text-xs text-zinc-500 mt-1.5 mono">${money(a.daily_spent)} / ${money(cap)} daily</div>` :
        `<div class="text-xs text-zinc-600 mt-1.5">no spend cap (utility agent)</div>`}`;
    el.appendChild(div);
  }
  el.querySelectorAll(".revokeBtn").forEach((b) => b.onclick = async () => {
    const id = b.dataset.agent, revoked = b.dataset.revoked === "true";
    await fetch(`/admin/agent/${id}/${revoked ? "restore" : "revoke"}`, { method: "POST" });
    refresh();
  });
}

function renderPending(pending) {
  const el = $("pending");
  if (!pending.length) { el.innerHTML = '<div class="text-slate-500 text-sm">No actions awaiting approval.</div>'; return; }
  el.innerHTML = "";
  for (const p of pending) {
    const r = p.req;
    const div = document.createElement("div");
    div.className = "border border-amber-800/50 bg-amber-950/20 rounded-lg p-3 flex items-center justify-between gap-3";
    div.innerHTML = `
      <div class="text-sm">
        <span class="badge-HOLD px-1.5 py-0.5 rounded text-xs font-bold">risk ${p.risk}</span>
        <span class="mono ml-2 text-[13px]">${r.agent_id}</span> · ${r.action} ·
        <span class="mono text-[13px]">${money(r.amount)}</span> → ${r.counterparty || "—"}
      </div>
      <div class="flex gap-2">
        <button data-seq="${p.seq}" class="apprBtn text-xs font-semibold px-2.5 py-1.5 rounded-md bg-emerald-700 hover:bg-emerald-600">Approve</button>
        <button data-seq="${p.seq}" class="rejBtn text-xs font-semibold px-2.5 py-1.5 rounded-md bg-red-800 hover:bg-red-700">Reject</button>
      </div>`;
    el.appendChild(div);
  }
  el.querySelectorAll(".apprBtn").forEach((b) => b.onclick = async () => {
    await fetch(`/admin/pending/${b.dataset.seq}/approve`, { method: "POST" }); refresh();
  });
  el.querySelectorAll(".rejBtn").forEach((b) => b.onclick = async () => {
    await fetch(`/admin/pending/${b.dataset.seq}/reject`, { method: "POST" }); refresh();
  });
}

function renderChart(agents) {
  const spend = agents.filter((a) => a.caps.daily);
  const labels = spend.map((a) => a.agent_id.replace("-agent", ""));
  const used = spend.map((a) => a.daily_spent);
  const caps = spend.map((a) => a.caps.daily);
  if (!spendChart) {
    spendChart = new Chart($("spendChart"), {
      type: "bar",
      data: { labels, datasets: [
        { label: "spent", data: used, backgroundColor: "#E8590C" },
        { label: "daily cap", data: caps, backgroundColor: "#262c37" }]},
      options: { responsive: true, scales: { y: { ticks: { color: "#6b7280", font: { family: "IBM Plex Mono" } }, grid: { color: "#1d222b" } },
        x: { ticks: { color: "#9aa1ad", font: { family: "IBM Plex Mono" } }, grid: { display: false } } },
        plugins: { legend: { labels: { color: "#9aa1ad", font: { family: "Instrument Sans" } } } } }
    });
  } else {
    spendChart.data.labels = labels;
    spendChart.data.datasets[0].data = used;
    spendChart.data.datasets[1].data = caps;
    spendChart.update("none");
  }
}

async function loadAudit() {
  let recs;
  try { recs = await (await fetch("/audit?limit=12")).json(); } catch { return; }
  const body = $("auditBody");
  body.innerHTML = "";
  for (const r of recs) {
    const tr = document.createElement("tr");
    tr.className = "border-t border-[#232935]";
    tr.innerHTML = `<td class="py-1.5 pr-3 text-zinc-500">${r.seq}</td>
      <td class="pr-3 text-zinc-300">${r.agent_id}</td>
      <td class="pr-3 text-zinc-400">${r.action}</td>
      <td class="pr-3 text-zinc-300">${r.amount ? money(r.amount) : "—"}</td>
      <td class="pr-3"><span class="badge-${r.outcome} px-1.5 rounded">${r.outcome}</span></td>
      <td class="pr-3 text-zinc-600">${r.hash.slice(0, 12)}…</td>`;
    body.appendChild(tr);
  }
}

// ---------------------------------------------------------------- controls
$("estopBtn").onclick = async () => {
  const t0 = performance.now();
  const r = await (await fetch("/admin/emergency-stop", { method: "POST" })).json();
  const rt = (performance.now() - t0).toFixed(1);
  $("haltLatency").textContent = `halted · server flip ${r.flip_latency_ms}ms · round-trip ${rt}ms`;
  refresh();
};
$("resumeBtn").onclick = async () => {
  await fetch("/admin/resume", { method: "POST" });
  $("haltLatency").textContent = "";
  refresh();
};
$("verifyBtn").onclick = async () => {
  const r = await (await fetch("/audit/verify")).json();
  $("verifyResult").innerHTML = r.ok
    ? `<span class="text-emerald-400">✓ Integrity verified — ${r.detail}</span>`
    : `<span class="text-red-400">✗ TAMPER DETECTED — ${r.detail}</span>`;
};
$("tamperBtn").onclick = async () => {
  await fetch("/admin/audit/tamper", { method: "POST" });
  $("verifyResult").innerHTML = `<span class="text-slate-400">A stored record was altered by a simulated attacker. Click “Verify integrity”.</span>`;
  loadAudit();
};
$("cfgSave").onclick = async () => {
  await fetch("/admin/config", { method: "PUT", headers: { "Content-Type": "application/json" },
    body: JSON.stringify({
      fleet_daily_cap: Number($("cfgFleet").value),
      risk_threshold: Number($("cfgRisk").value),
      hitl_enabled: $("cfgHitl").checked }) });
  refresh();
};

// ---------------------------------------------------------------- boot
connectWS();
refresh();
setInterval(refresh, 1000);
