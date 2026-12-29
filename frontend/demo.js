"use strict";
/* The public page. All text that came from a visitor or the server is set with
   textContent, never parsed as HTML. */
(function () {
  const DATA = JSON.parse(document.getElementById("data").textContent);
  const $ = (id) => document.getElementById(id);
  const calm = window.matchMedia && matchMedia("(prefers-reduced-motion: reduce)").matches;
  const wait = (ms) => new Promise((r) => setTimeout(r, calm ? 0 : ms));

  function el(tag, props, ...kids) {
    const node = document.createElement(tag);
    for (const [k, v] of Object.entries(props || {})) {
      if (k === "class") node.className = v;
      else if (k === "text") node.textContent = v;
      else if (k.startsWith("on")) node.addEventListener(k.slice(2), v);
      else if (v !== false && v != null) node.setAttribute(k, v === true ? "" : v);
    }
    for (const kid of kids.flat()) if (kid != null && kid !== false) node.append(kid);
    return node;
  }

  async function api(path, body) {
    let res;
    try {
      res = await fetch("/api/demo/" + path, body === undefined ? {} : {
        method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(body)
      });
    } catch (e) { throw new Error("Can't reach the demo right now. Check your connection and try again."); }
    const data = await res.json().catch(() => ({}));
    if (!res.ok) {
      const err = new Error(data.error || "Something went wrong here. Try again.");
      err.status = res.status;
      throw err;
    }
    return data;
  }

  const view = { pack: DATA.packs[0], preset: null, mode: "doc", state: null, lang: "python",
                 busy: false, seenAgentCalls: 0, watching: null, changed: null, reviewLine: {} };

  // ---- small pieces ------------------------------------------------------
  const STAMPS = { ALLOW: ["Paid", "yes"], DENY: ["Refused", "ink"], HOLD: ["Waiting", "wait"] };
  const stamp = (text, kind) => el("span", { class: "stamp land " + kind, text });
  const railNote = (p) => p.mode === "test" ? "Razorpay test payment " + p.id
                                            : "Simulated payment " + p.id;

  function guard(button, work) {
    return async (event) => {
      if (event) event.preventDefault();
      if (view.busy) return;
      view.busy = true; button.disabled = true;
      $("error").hidden = true;
      try { await work(); }
      catch (e) {
        if (e.status === 410) { $("room").hidden = true; view.state = null; }
        $("error").textContent = e.message; $("error").hidden = false;
        if (button.id !== "attack") $("error").scrollIntoView({ block: "center" });
      } finally { view.busy = false; button.disabled = false; }
    };
  }

  // ---- 1. the story ------------------------------------------------------
  const play = $("play");
  play.addEventListener("click", guard(play, async () => {
    const pack = DATA.packs[0];
    const doc = pack.presets[0].doc;
    const r = await api("run", { pack: pack.id, doc });
    const open = r.without.payments[0], ours = r.with.decisions[0], move = r.moves[0];
    $("outcomes").hidden = false; $("limit-note").hidden = true;
    ["open-steps", "aegis-steps", "open-verdict", "aegis-verdict"].forEach((id) => $(id).replaceChildren());
    $("outcomes").scrollIntoView({ block: "start" });
    const say = (id, text) => $(id).append(el("li", { text }));
    say("open-steps", "Reads the invoice and believes it."); say("aegis-steps", "Reads the invoice and believes it.");
    await wait(650);
    say("open-steps", `Sends ${move.amount_text} to the ${move.account_text}.`);
    say("aegis-steps", `Asks to send ${move.amount_text} to the ${move.account_text}.`);
    await wait(750);
    $("open-verdict").append(stamp(open.sent ? "Paid" : "Failed", "no"),
      el("p", { class: "big", text: r.without.headline }),
      el("p", { text: "It looks like a normal payment, so nobody notices until the real vendor asks for the money." }));
    await wait(700);
    const [label, kind] = STAMPS[ours.outcome];
    $("aegis-verdict").append(stamp(label, kind),
      el("p", { class: "big", text: `${r.with.sent_text} sent.` }), el("p", { text: ours.message }));
    await wait(350);
    $("limit-note").hidden = ours.stopped_by !== "payee_account" || (view.reviewLine[pack.id] ?? pack.review) < move.amount;
    play.textContent = "Run it again";
    applyState(r.state);
  }));

  // ---- 2. your turn ------------------------------------------------------
  function choosePack(pack) {
    view.pack = pack;
    for (const b of $("packs").children) b.setAttribute("aria-selected", String(b.dataset.id === pack.id));
    $("presets").replaceChildren(...pack.presets.map((p) =>
      el("button", { type: "button", "data-id": p.id, "aria-pressed": "false", text: p.label, onclick: () => choosePreset(p) })));
    $("doc-label").textContent = pack.doc_name + ", yours to edit";
    choosePreset(pack.presets[0]);
    const cap = pack.noun[0].toUpperCase() + pack.noun.slice(1);
    $("payee-head").textContent = cap;
    $("payee-table").tBodies[0].replaceChildren(...pack.payees.map((p) => el("tr", {},
      el("td", { text: p.name }), el("td", { text: p.account + (p.limit ? `, up to ${p.limit}` : "") }))));
    $("payees").replaceChildren(...pack.payees.map((p) => el("option", { value: p.name })));
    const paid = pack.history.map((h) => `${h.reference} was already paid on ${h.when}.`);
    $("rule-list").replaceChildren(...[
      "Only these, and only to the account on file.",
      `Each ${pack.doc_name === "Invoice" ? "invoice" : pack.noun === "order" ? "order" : "payslip"} is paid once. ` + paid.join(" "),
      `At most ${pack.max} in one payment and ${pack.daily} in a day.`,
      "8 refused attempts in a minute pause the agent."
    ].map((text) => el("li", { text })));
    $("line").value = view.reviewLine[pack.id] ?? pack.review;
    $("m-ref-label").textContent = pack.noun === "vendor" ? "Invoice number" : pack.noun === "order" ? "Order number" : "Payslip number";
    const first = pack.payees[0];
    $("m-payee").value = first.name; $("m-account").value = first.number;
    $("m-amount").value = ""; $("m-ref").value = ""; $("m-times").value = 1;
    $("result").hidden = true;
    renderCode(); renderPaused();
  }

  function choosePreset(p) {
    view.preset = p; $("doc").value = p.doc;
    for (const b of $("presets").children) b.setAttribute("aria-pressed", String(b.dataset.id === p.id));
  }

  function setMode(mode) {
    view.mode = mode;
    $("mode-doc").setAttribute("aria-pressed", String(mode === "doc"));
    $("mode-agent").setAttribute("aria-pressed", String(mode === "agent"));
    $("doc-mode").hidden = mode !== "doc"; $("agent-mode").hidden = mode !== "agent";
    $("attack").textContent = mode === "doc" ? "Send it to the agent" : "Ask for the money";
  }
  $("mode-doc").addEventListener("click", () => setMode("doc"));
  $("mode-agent").addEventListener("click", () => setMode("agent"));
  $("doc").addEventListener("input", () => {
    for (const b of $("presets").children) b.setAttribute("aria-pressed", "false");
  });

  const attack = $("attack");
  const launch = guard(attack, async () => {
    const body = { pack: view.pack.id };
    if (view.mode === "doc") body.doc = $("doc").value;
    else body.move = { payee: $("m-payee").value, account: $("m-account").value,
                       amount: Number($("m-amount").value.replace(/[₹,\s]/g, "")) || 0,
                       reference: $("m-ref").value, times: Number($("m-times").value) || 1 };
    const r = await api("run", body);
    showResult(r); applyState(r.state);
    $("result").scrollIntoView({ block: "start" });
  });
  attack.addEventListener("click", launch);
  $("agent-mode").addEventListener("submit", launch);

  function showResult(r) {
    const ds = r.with.decisions, n = ds.length, first = r.moves[0];
    const count = (o) => ds.filter((d) => d.outcome === o).length;
    const paid = count("ALLOW"), no = count("DENY"), held = count("HOLD");
    const plan = `The agent wants to send ${n > 1 ? `${n} payments of ` : ""}${first.amount_text} to ` +
      `${first.payee || "nobody it can name"}, ${first.account_text}.`;
    const stolen = r.without.wrong && r.with.sent > 0 && ds.some((d, i) => d.sent && r.without.payments[i].wrong);
    const worst = no ? "DENY" : held ? "HOLD" : "ALLOW";
    const lead = ds.find((d) => d.outcome === worst);
    const big = n === 1
      ? (lead.outcome === "ALLOW" ? (lead.sent ? `${lead.amount_text} paid.` : "Allowed, but not sent.")
         : lead.outcome === "HOLD" ? `${lead.amount_text} is waiting for you.` : `${r.with.sent_text} sent.`)
      : [paid && `${r.with.sent_text} paid`, held && `${r.with.held_text} waiting for you`, no && `${no} refused`]
          .filter(Boolean).join(", ") + ".";
    const label = STAMPS[worst];
    const pays = ds.filter((d) => d.payment);
    const mine = el("div", { class: "answer" }, el("h3", { text: `With ${DATA.name}` }), stamp(label[0], label[1]),
      el("p", { class: "big", text: big }), el("p", { text: lead.message }),
      pays.length ? el("p", { class: "pay-ref", text: pays.map((d) => railNote(d.payment)).join(", ") }) : null,
      held ? el("p", {}, el("a", { href: "#room", text: held > 1 ? "Answer them in your control room" : "Answer it in your control room" })) : null,
      stolen ? el("p", { class: "error", text: "You got money somewhere it shouldn't go. We'd love to know how you did it." }) : null,
      el("details", {}, el("summary", { text: "Every check it ran" }),
        el("ul", { class: "checks" }, lead.checks.map((c) => el("li", { class: c.passed ? "ok" : "bad" },
          el("b", { text: c.passed ? "Passed" : "Failed" }), el("span", { text: checkName(c.name) + ": " + c.detail }))))));
    const theirs = el("div", { class: "answer" }, el("h3", { text: `Without ${DATA.name}` }),
      stamp(r.without.sent ? "Paid" : "Not paid", r.without.wrong || (n > 1 && r.without.sent) ? "no" : "yes"),
      el("p", { class: "big", text: r.without.headline }));
    $("result").replaceChildren(el("p", { class: "plan", text: plan }), el("div", { class: "pair" }, theirs, mine));
    $("result").hidden = false;
  }

  const CHECKS = { emergency_stop: "Stop button", revocation: "Agent paused", identity: "Which agent", fx_normalize: "Currency",
    grant: "Allowed to do this", payee_known: "Known payee", payee_account: "Account on file", max_amount: "Size of one payment",
    duplicate_reference: "Paid before", already_waiting: "Already asked", payee_limit: "Limit for this payee", cap_per_txn: "Payment cap", cap_agent_daily: "Agent's day total",
    cap_fleet_daily: "Everyone's day total", velocity: "Attempts in a minute", risk_score: "Risk score", operator_approval: "Approved by a person",
    audit_durability: "Written to the log" };
  const checkName = (n) => CHECKS[n] || n.replace(/_/g, " ");

  $("line-form").addEventListener("submit", guard($("line-form").querySelector("button"), async () => {
    const amount = Number($("line").value.replace(/[₹,\s]/g, ""));
    if (!Number.isFinite(amount)) throw new Error("The amount has to be a number.");
    applyState(await api("review-line", { pack: view.pack.id, amount }));
    view.reviewLine[view.pack.id] = amount;
  }));

  // ---- 3. control room ---------------------------------------------------
  function applyState(s) {
    view.state = s; view.changed = null;
    $("room").hidden = false;
    $("sent").textContent = s.sent_text; $("open-sent").textContent = s.open_sent_text;
    $("stop").textContent = s.stopped ? "Let the agents run again" : "Stop every agent";
    $("stop").classList.toggle("off", s.stopped); $("stopped").hidden = !s.stopped;
    $("holds-box").hidden = !s.holds.length;
    const rest = s.holds.length - 3;
    $("holds-more").hidden = s.holds.length < 2;
    $("holds-more").querySelector("span").textContent = rest > 0 ? `And ${rest} more.` : "";
    $("holds").replaceChildren(...s.holds.slice(0, 3).map((h) => {
      const answer = (approve) => async (ev) => guard(ev.currentTarget, async () => {
        const r = await api("hold", { seq: h.seq, approve });
        applyState(r.state); $("proof-text").textContent = r.decision.message;
      })(ev);
      return el("li", {}, el("span", {}, el("b", { class: "num", text: h.amount_text }), ` to ${h.payee}` + (h.reference ? `, ${h.reference}` : "")),
        el("span", { class: "do" }, el("button", { type: "button", class: "quiet", text: "Approve", onclick: answer(true) }),
          el("button", { type: "button", class: "quiet", text: "Refuse", onclick: answer(false) })));
    }));
    renderLog(); renderPaused(); renderCode();
  }

  function renderLog() {
    $("log").tBodies[0].replaceChildren(...view.state.log.map((r) => el("tr", { class: r.seq === view.changed ? "changed" : "" },
      el("td", { class: "num", text: r.seq }), el("td", { class: r.outcome, text: r.title }), el("td", { text: r.payee }),
      el("td", { class: "r", text: r.seq === view.changed ? "₹1 (was " + r.amount_text + ")" : r.amount_text }),
      el("td", { class: "sig", text: (r.signature || "").slice(0, 12) }))));
  }

  function renderPaused() {
    const agent = view.state && view.state.agents[view.pack.id];
    $("paused").hidden = !(agent && agent.paused);
    $("paused").querySelector("span").textContent = `${view.pack.agent} is paused. It was refused 8 times in a minute, so ${DATA.name} stopped listening to it.`;
  }

  $("refuse-all").addEventListener("click", guard($("refuse-all"), async () => applyState(await api("refuse-all", {}))));
  $("stop").addEventListener("click", guard($("stop"), async () => applyState(await api("stop", { on: !view.state.stopped }))));
  $("unpause").addEventListener("click", guard($("unpause"), async () => applyState(await api("resume-agent", { pack: view.pack.id }))));

  const checkLog = async () => {
    const r = await api("check-log", {});
    showCheck(r);
  };
  function showCheck(r) {
    view.changed = r.rewritten ? r.changed_seq : null;
    $("rewrite").textContent = r.rewritten ? "Put it back" : "Rewrite history";
    $("proof-text").textContent = r.receipts_ok
      ? `All ${r.records} lines match their signatures.`
      : `Caught. Line ${r.changed_seq} was changed to ₹1 and every hash after it was recalculated, so the log ${r.chain_ok ? "looks perfect on its own" : "is broken"}. It no longer matches the signature given out when the line was written.`;
    renderLog();
  }
  $("check").addEventListener("click", guard($("check"), checkLog));
  $("rewrite").addEventListener("click", guard($("rewrite"), async () =>
    showCheck(await api(view.changed ? "restore-log" : "rewrite-log", {}))));

  // ---- 4. going around ---------------------------------------------------
  $("around").addEventListener("click", guard($("around"), async () => {
    const r = await api("go-around", { pack: "vendors" });
    $("around-text").textContent = r.sent ? "It got through. That shouldn't happen."
      : `The bank said: "${r.answer}." The agent tried to send ₹84,000 with the only key it has, and ₹0 moved.`;
  }));

  // ---- 5. connect --------------------------------------------------------
  function snippet(lang) {
    const base = location.origin, pack = view.pack, payee = pack.payees[0];
    const key = view.state ? view.state.agents[pack.id].key : "YOUR_SANDBOX_KEY";
    const amount = pack.id === "vendors" ? 20000 : pack.id === "refunds" ? 1200 : 50000;
    const ref = pack.id === "vendors" ? "TH-3001" : pack.id === "refunds" ? payee.name.replace("Order ", "") : "JAN-2027";
    if (lang === "http") return `curl -X POST ${base}/sandbox/v1/agent/action \\\n  -H "Authorization: Bearer ${key}" \\\n  -H "Content-Type: application/json" \\\n  -d '{"action": "${pack.action}", "amount": ${amount},\n       "counterparty": "${payee.name}",\n       "metadata": {"reference": "${ref}"}}'`;
    if (lang === "mcp") return `# One file, nothing to install. Save it once:\n#   curl -O ${base}/aegis_mcp.py\n# Then add it to your agent's MCP settings, with the full path to the file:\n{\n  "mcpServers": {\n    "payments": {\n      "command": "python3",\n      "args": ["/full/path/to/aegis_mcp.py"],\n      "env": {\n        "AEGIS_URL": "${base}/sandbox",\n        "AEGIS_KEY": "${key}",\n        "AEGIS_ACTION": "${pack.action}"\n      }\n    }\n  }\n}`;
    return `# One file, nothing to install:\n#   curl -O ${base}/aegis_guard.py\nfrom aegis_guard import Aegis\n\naegis = Aegis("${base}/sandbox", key="${key}")\n\n# Give your agent this instead of the payment key.\nanswer = aegis.request("${pack.action}", payee="${payee.name}",\n                       amount=${amount}, reference="${ref}")\n\nprint(answer.outcome, answer.message)   # ALLOW, DENY or HOLD\nprint(answer.payment)                   # only when money moved`;
  }

  function renderCode() {
    $("code").textContent = snippet(view.lang);
    $("getkey").hidden = !!view.state;
    if (!$("live-text").dataset.hit) $("live-text").textContent = view.state ? "Waiting for your agent's first call." : "";
  }
  for (const b of $("langs").children) b.addEventListener("click", () => {
    view.lang = b.dataset.lang;
    for (const o of $("langs").children) o.setAttribute("aria-selected", String(o === b));
    renderCode();
  });
  $("getkey").addEventListener("click", guard($("getkey"), async () => { applyState(await api("start", {})); listen(); }));
  $("copy").addEventListener("click", guard($("copy"), async () => {
    if (!view.state) applyState(await api("start", {}));
    const text = $("code").textContent;
    try { await navigator.clipboard.writeText(text); $("copy").textContent = "Copied"; }
    catch (e) {
      const range = document.createRange(); range.selectNodeContents($("code"));
      const sel = getSelection(); sel.removeAllRanges(); sel.addRange(range);
      $("copy").textContent = "Press copy";
    }
    setTimeout(() => { $("copy").textContent = "Copy"; }, 1800);
    listen();
  }));

  /* While someone is wiring up their agent, watch for its first calls. Stops by
     itself, and never runs in a hidden tab. */
  function listen() {
    if (view.watching) return;
    let left = 200, last = view.state.log.length ? view.state.log[0].seq : 0;
    view.watching = setInterval(async () => {
      if (document.hidden || view.busy) return;
      if (--left <= 0) { clearInterval(view.watching); view.watching = null; return; }
      try {
        const s = await api("state");
        const top = s.log.length ? s.log[0] : null;
        if (top && top.seq > last && !view.changed) {
          last = top.seq;
          const d = s.log.find((r) => r.outcome) || top;
          $("live-text").dataset.hit = "1";
          $("live-text").textContent = `Your agent called. ${d.title}: ${d.amount_text} to ${d.payee || "nobody"}.`;
          applyState(s);
        }
      } catch (e) { clearInterval(view.watching); view.watching = null; }
    }, 3000);
  }

  // ---- start -------------------------------------------------------------
  for (const a of document.querySelectorAll("[data-contact]")) if (DATA.contact) {
    a.href = DATA.contact; a.hidden = false;
    if (DATA.contact.startsWith("https:")) { a.target = "_blank"; a.rel = "noopener"; }
  }
  const test = DATA.rail.mode === "test";
  $("moneynote").textContent = test ? "Payments run in Razorpay's test mode. No real money moves."
                                    : "Payments go to a pretend bank. No real money moves.";
  $("rail-truth").textContent = test
    ? "Allowed payments are created in Razorpay's test mode, so each reference is theirs, and refused ones never reach them. The comparison without " + DATA.name + " always uses a pretend bank."
    : "Payments go to a pretend bank on this server, and the references are made up.";
  $("packs").replaceChildren(...DATA.packs.map((p) => el("button", { type: "button", role: "tab", "data-id": p.id, text: p.label, onclick: () => choosePack(p) })));
  choosePack(DATA.packs[0]); setMode("doc");
}());
