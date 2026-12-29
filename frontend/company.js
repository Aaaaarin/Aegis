"use strict";
/* A company's own Aegis. The queue, rules and log come from desk.js, the same as on
   the public demo. */
(function () {
  const DATA = JSON.parse(document.getElementById("data").textContent);
  const $ = (id) => document.getElementById(id);
  const { el, caller, button, form, rulesView, waitingItem, logRow, payeeFields, billFields, limitFields } = window.Desk;
  const api = caller("/api/");
  const view = { state: null, slot: null, key: null, busy: false, open: {} };

  // ---- the door ----------------------------------------------------------
  const wanted = () => {                 // only ever a page of ours
    const m = location.hash.match(/^#next=(\/approve\/\d+)$/);
    return m && m[1];
  };
  function door(message) {
    $("inside").hidden = $("me").hidden = true; $("door").hidden = false; view.state = null;
    const code = (location.hash.match(/^#setup=([\w-]+)$/) || [])[1];
    const making = DATA.new;
    $("door-title").textContent = making ? `Set up ${DATA.name}` : "Sign in";
    $("door-text").textContent = !making ? "" : code ? "Make the owner's account. You can add other people after that."
      : "Open the setup address that was printed when the server started.";
    $("door-error").textContent = message || ""; $("door-error").hidden = !message;
    if (making && !code) { $("door-form").hidden = true; return; }
    $("door-form").replaceChildren(form([["name", "Your name", { autocomplete: "username", maxlength: 40 }],
      ["password", making ? "A password, 10 characters or more" : "Password", { type: "password", maxlength: 200, autocomplete: making ? "new-password" : "current-password" }]],
      making ? "Make my account" : "Sign in", async (v, btn) => {
        btn.disabled = true;
        try {
          await api(making ? "setup" : "login", { ...v, code });
          DATA.new = false;
          const next = wanted();
          if (next) { location.assign(next); return; }
          history.replaceState(null, "", "/"); await load();
        } catch (e) { $("door-error").textContent = e.message; $("door-error").hidden = false; }
        finally { btn.disabled = false; }
      }));
  }

  // ---- doing something ---------------------------------------------------
  async function act(btn, work) {
    if (view.busy) return;
    view.busy = true; if (btn) btn.disabled = true;
    $("error").hidden = true;
    try { await work(); }
    catch (e) {
      if (e.status === 401) { door("Your sign-in ended. Sign in again."); return; }
      $("error").textContent = e.message; $("error").hidden = false; $("error").scrollIntoView({ block: "center" });
    } finally { view.busy = false; if (btn) btn.disabled = false; }
  }
  const change = (path, body, btn, after) => act(btn, async () => {
    const out = await api(path, body);
    if (after) after(out);
    draw(out.state || out);
  });
  const agent = () => view.state.agents[view.slot];
  const edit = (path, body, btn, after) => change(path, { pack: view.slot, ...body }, btn, after);

  // ---- drawing -----------------------------------------------------------
  function draw(s) {
    view.state = s;
    $("door").hidden = true; $("inside").hidden = $("me").hidden = false;
    $("me").querySelector("span").textContent = `${s.me}, ${s.role}`;
    const n = s.waiting.length, slots = Object.keys(s.agents);
    if (!s.agents[view.slot]) view.slot = slots[0] || null;
    $("h-now").textContent = n ? `${n} payment${n > 1 ? "s are" : " is"} waiting for you.` : "Nothing is waiting for you.";
    $("now-text").textContent = !slots.length ? "Start by adding an agent below, then the people it may pay."
      : s.rail.mode === "test" ? "Payments that pass can also be made in Razorpay's test mode. No real money moves there."
      : `${DATA.name} says yes or no. Your own code makes the payment.`;
    $("stopped").hidden = !s.stopped;
    $("stop").hidden = !s.can.answer || !slots.length; $("stop").classList.toggle("off", s.stopped);
    $("stop").textContent = s.stopped ? "Let the agents run again" : "Stop every agent";
    $("refuse-all").hidden = !s.can.answer || s.waiting.filter((w) => w.kind === "hold").length < 2;
    $("messages").textContent = s.messages === null ? "Nobody is messaged about waiting payments yet. The setup guide shows how to turn that on."
      : s.messages.error ? `The last approval message couldn't be sent (${s.messages.error}).` : "";
    $("holds").replaceChildren(...s.waiting.map((w) => waitingItem(w, (item, choice, btn) => item.kind === "hold"
      ? change("hold", { seq: item.seq, approve: choice === "approve" }, btn, (r) => { $("proof-text").textContent = r.decision.message; })
      : change("unconfirmed", { seq: item.seq, paid: choice === "paid" }, btn), s.can.answer)));
    $("tabs").replaceChildren(...slots.map((slot) => el("button", { type: "button", role: "tab", "aria-selected": String(slot === view.slot),
      text: s.agents[slot].name, onclick: () => { view.slot = slot; view.key = null; view.open = {}; draw(view.state); } })));
    $("new-agent").hidden = !s.can.edit; if (!slots.length) $("new-agent").open = true;
    drawAgent(); drawPeople();
    $("log").tBodies[0].replaceChildren(...s.log.map((r) => logRow(r, false)));
  }

  /* A section that stays open while the page is redrawn around it. */
  function fold(name, title, ...kids) {
    const node = el("details", { open: !!view.open[name] }, el("summary", { text: title }), kids);
    node.addEventListener("toggle", () => { view.open[name] = node.open; });
    return node;
  }

  function drawAgent() {
    if (!view.slot) { $("agent").replaceChildren(); return; }
    const a = agent(), can = view.state.can.edit, kind = { noun: a.noun };
    const list = (what, hint) => {
      const box = el("textarea", { "aria-label": hint });
      return el("div", { class: "add" }, el("p", { class: "sub", text: hint }), box,
        button("Add them all", (ev) => edit("paste", { what, lines: box.value }, ev.currentTarget)));
    };
    const swap = (values, btn) => act(btn, async () => {
      try { draw(await api("payee", { pack: view.slot, ...values })); }
      catch (e) {
        if (e.status !== 409 || !/on file with/.test(e.message)) throw e;
        view.swap = { values, message: e.message }; drawAgent();
      }
    });
    const ask = view.swap && el("div", { class: "banner" }, el("p", { text: view.swap.message }),
      button("I've called them, change it", (ev) => { const v = view.swap.values; view.swap = null; edit("payee", { ...v, replace: true }, ev.currentTarget); }), " ",
      button("Leave it", () => { view.swap = null; drawAgent(); }));
    $("agent").replaceChildren(...[
      a.paused && el("p", { class: "banner" }, `${a.name} is paused, so it's refused every time. `,
        view.state.can.answer && button("Let it run again", (ev) => edit("pause", { on: false }, ev.currentTarget))),
      el("div", { class: "bench" },
        el("div", { class: "rules" }, rulesView(kind, a, (path, body, btn) => edit(path, body, btn), can),
          el("ul", {}, [`A person decides once someone would get more than ${a.review_text} in a day.`,
            `At most ${a.max_text} in one payment and ${a.daily_text} in a day.`,
            a.match_bills && "A bill that isn't on your list waits for a person."].filter(Boolean).map((text) => el("li", { text })))),
        el("div", { class: "desk" }, ask || null,
          view.key && view.key.agent === view.slot ? keyCard(a) : null,
          can && fold("payee", `Add or change ${a.noun === "order" || a.noun === "employee" ? "an" : "a"} ${a.noun}`, form(payeeFields(kind), "Save", swap),
            list("payees", "Or paste a list, one to a line: name, account, limit.")),
          can && a.match_bills && a.payees.length > 0 && fold("bill", "Add a bill you're expecting",
            form(billFields(a.payees), "Save", (v, btn) => edit("bill", v, btn)), list("bills", "Or paste a list, one to a line: name, bill number, amount.")),
          can && fold("limits", "Change the limits", form(limitFields(a), "Save", (v, btn) => edit("limits", v, btn))),
          can && fold("key", "Connect it", el("p", { class: "sub", text: "Make a key for this agent. Making a new one stops the old one." }),
            button("Make a new key", (ev) => change("key", { pack: view.slot }, ev.currentTarget, (r) => { view.key = r; }))),
          view.state.can.answer && !a.paused && button("Pause this agent", (ev) => edit("pause", { on: true }, ev.currentTarget))))
    ].filter(Boolean));
  }

  async function copyCode(ev) {
    const btn = ev.currentTarget, pre = btn.parentNode.querySelector("pre");
    try { await navigator.clipboard.writeText(pre.textContent); btn.textContent = "Copied"; }
    catch (e) {                          // clipboards need https; selecting it always works
      const range = document.createRange(); range.selectNodeContents(pre);
      const sel = getSelection(); sel.removeAllRanges(); sel.addRange(range); btn.textContent = "Press copy";
    }
  }

  function keyCard(a) {
    const base = location.origin;
    return el("div", {}, el("h3", { text: `${a.name}'s key. It's shown once, so copy it now.` }),
      el("div", { class: "code" }, button("Copy", copyCode, "quiet copy"), el("pre", { tabindex: "0", text: view.key.agent === "books"
        ? `curl -X POST ${base}/v1/bills \\\n  -H "Authorization: Bearer ${view.key.key}" \\\n  -H "Content-Type: application/json" \\\n  -d '{"agent": "${view.slot}", "bills": [\n        {"payee": "Name on the list", "reference": "INV-1", "amount": 1000}]}'`
        : `# curl -O ${base}/aegis_guard.py\nfrom aegis_guard import Aegis\n\naegis = Aegis("${base}", key="${view.key.key}")\n\n@aegis.guard("${a.action}")\ndef pay(payee, amount, reference, account=None):\n    ...   # your payment code, which only runs after a yes` })));
  }

  function drawPeople() {
    const s = view.state;
    $("people").replaceChildren(...(s.can.edit ? [
      el("table", { class: "people" }, el("tbody", {}, s.people.map((p) => el("tr", {}, el("td", { text: p.name }), el("td", { text: p.role }),
        el("td", {}, p.name !== s.me && button("Remove", (ev) => change("remove-person", { name: p.name }, ev.currentTarget), "gone")))))),
      el("details", {}, el("summary", { text: "Add someone" }),
        el("p", { class: "sub", text: "An owner can do everything. An approver answers payments and can stop agents. A viewer can only look. Give them the password yourself, and ask them to change it." }),
        form([["name", "Name", { maxlength: 40 }], ["role", "They are", { options: [["approver", "An approver"], ["owner", "An owner"], ["viewer", "A viewer"]] }],
          ["password", "A first password, 10 characters or more", { type: "password", maxlength: 200, autocomplete: "new-password" }]], "Add them", (v, btn) => change("person", v, btn))),
      el("details", {}, el("summary", { text: "Let your accounting software add bills" }),
        el("p", { class: "sub", text: "This key can add bills you're expecting and nothing else. Never give it to an agent." }),
        view.key && view.key.agent === "books" ? keyCard({ name: "The books", action: "" }) : null,
        button("Make a new key", (ev) => change("key", { pack: "books" }, ev.currentTarget, (r) => { view.key = r; })))
    ] : []));
  }

  // ---- fixed parts -------------------------------------------------------
  $("new-agent-form").replaceChildren(form([["name", "What to call it", { maxlength: 40 }],
    ["kind", "What it pays", { options: DATA.kinds.map((k) => [k.id, k.label]) }]], "Add it", (v, btn) => change("agent", v, btn, (r) => {
      view.key = r; view.slot = r.agent; view.open = { payee: true }; $("new-agent").open = false;
    })));
  $("password").replaceChildren(form([["old", "Your password now", { type: "password", autocomplete: "current-password", maxlength: 200 }],
    ["new", "The new one, 10 characters or more", { type: "password", autocomplete: "new-password", maxlength: 200 }]], "Change it",
    (v, btn) => act(btn, async () => { await api("password", v); door("Your password is changed. Sign in with the new one."); })));
  $("stop").addEventListener("click", (ev) => change("stop", { on: !view.state.stopped }, ev.currentTarget));
  $("refuse-all").addEventListener("click", (ev) => change("refuse-all", {}, ev.currentTarget));
  $("signout").addEventListener("click", (ev) => act(ev.currentTarget, async () => { await api("logout", {}); door(); }));
  $("check").addEventListener("click", (ev) => act(ev.currentTarget, async () => {
    const r = await api("check-log", {});
    $("proof-text").textContent = r.receipts_ok && r.chain_ok ? `All ${r.records} lines match their signatures.`
      : `Line ${r.changed_seq || "?"} doesn't match its signature. Someone changed this log outside ${DATA.name}.`;
  }));

  async function load() { draw(await api("state")); }
  /* Keep the queue fresh, but never redraw under someone who is typing. */
  setInterval(async () => {
    const typing = document.activeElement && /INPUT|TEXTAREA|SELECT/.test(document.activeElement.tagName);
    if (!view.state || view.busy || document.hidden || typing) return;
    try {
      const s = await api("state");
      if (!view.busy && (s.log[0] || {}).seq !== (view.state.log[0] || {}).seq) draw(s);
    } catch (e) { if (e.status === 401) door("Your sign-in ended. Sign in again."); }
  }, 8000);
  load().catch((e) => door(e.status === 401 ? "" : e.message));
}());
