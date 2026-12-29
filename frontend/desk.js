"use strict";
/* What the public demo and a company's own Aegis have in common: the queue, the
   rules and the log, drawn the same way in both. Everything that came from a person
   or a server is set with textContent, never parsed as HTML. */
window.Desk = (function () {
  function el(tag, props, ...kids) {
    const node = document.createElement(tag);
    for (const [k, v] of Object.entries(props || {})) {
      if (k === "class") node.className = v;
      else if (k === "text") node.textContent = v;
      else if (k === "value") node.value = v;
      else if (k.startsWith("on")) node.addEventListener(k.slice(2), v);
      else if (v !== false && v != null) node.setAttribute(k, v === true ? "" : v);
    }
    for (const kid of kids.flat()) if (kid != null && kid !== false) node.append(kid);
    return node;
  }

  const caller = (base) => async (path, body) => {
    let res;
    try {
      res = await fetch(base + path, body === undefined ? {} : {
        method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(body)
      });
    } catch (e) { throw new Error("Can't reach the server right now. Check your connection and try again."); }
    const data = await res.json().catch(() => ({}));
    if (!res.ok) {
      const err = new Error(data.error || "Something went wrong here. Try again.");
      err.status = res.status;
      throw err;
    }
    return data;
  };

  const number = (text) => String(text).replace(/[₹,\s]/g, "");
  const cap = (s) => s[0].toUpperCase() + s.slice(1);
  const button = (text, onclick, cls = "quiet") => el("button", { type: "button", class: cls, text, onclick });

  /* The queue. `answer(item, choice, button)` does the work. */
  function waitingItem(item, answer, may) {
    const press = (choice) => (ev) => answer(item, choice, ev.currentTarget);
    const what = [el("b", { class: "num", text: item.amount_text }), ` to ${item.payee || "nobody"}`,
      item.reference ? `, ${item.reference}` : ""];
    const choices = item.kind === "hold"
      ? [button("Approve", press("approve")), button("Refuse", press("refuse"))]
      : [button("It was paid", press("paid")), button("It wasn't, allow it again", press("unpaid"))];
    return el("li", {}, el("div", {}, el("p", {}, what), el("p", { class: "why", text: item.why })),
      may && el("span", { class: "do" }, choices));
  }

  function logRow(r, changed) {
    return el("tr", { class: changed ? "changed" : "" },
      el("td", { class: "num", text: r.seq }), el("td", { class: r.outcome, text: r.title }), el("td", { text: r.payee }),
      el("td", { class: "r", text: changed ? "₹1 (was " + r.amount_text + ")" : r.amount_text }),
      el("td", { class: "sig", text: (r.signature || "").slice(0, 12) }));
  }

  /* A small form: fields are [name, label, extra attributes]. */
  function form(fields, submit, go) {
    const inputs = {};
    const node = el("form", { class: "add" }, fields.map(([name, label, more]) => {
      const { options, ...attrs } = more || {};
      inputs[name] = options
        ? el("select", { name }, options.map(([v, t]) => el("option", { value: v, text: t })))
        : el("input", { name, autocomplete: "off", maxlength: 60, ...attrs });
      return el("label", {}, label, inputs[name]);
    }), el("button", { type: "submit", class: "quiet", text: submit }));
    node.addEventListener("submit", (ev) => {
      ev.preventDefault();
      const values = {};
      for (const [k, i] of Object.entries(inputs)) values[k] = i.value;
      go(values, node.querySelector("button"), () => { for (const i of Object.values(inputs)) if (i.tagName === "INPUT") i.value = ""; });
    });
    return node;
  }

  /* An agent's rules, and the forms that change them. `change(path, body, button)`
     sends one change and draws the page again. */
  function rulesView(kind, rules, change, may) {
    const out = [];
    const gone = (path, body, label) => may && el("button", { type: "button", class: "gone", text: "Remove", "aria-label": `Remove ${label}`,
      onclick: (ev) => change(path, body, ev.currentTarget) });
    out.push(el("table", {}, el("thead", {}, el("tr", {}, el("th", { text: cap(kind.noun) }), el("th", { text: "On file" }))),
      el("tbody", {}, rules.payees.length ? rules.payees.map((p) => el("tr", {}, el("td", { text: p.name }),
        el("td", {}, p.number, p.limit ? el("small", { text: `up to ${p.limit}` }) : null, gone("remove-payee", { name: p.name }, p.name))))
        : el("tr", {}, el("td", { colspan: 2, text: "Nobody yet, so every payment is refused." })))));
    if (rules.match_bills) {
      const more = rules.bill_count - rules.bills.length;
      out.push(el("details", { class: "bills", open: !!may }, el("summary", { text: `Bills you're expecting (${rules.bill_count})` }),
        el("table", {}, el("tbody", {}, rules.bills.map((b) => el("tr", {}, el("td", { text: `${b.payee}, ${b.reference}` }),
          el("td", {}, b.amount_text, gone("remove-bill", { payee: b.payee, reference: b.reference }, b.reference)))))),
        more > 0 ? el("p", { class: "fine", text: `And ${more} more.` }) : null));
    }
    return out;
  }

  const payeeFields = (kind) => [["name", `${cap(kind.noun)}${kind.noun === "order" ? " (like Order 1250)" : "'s name"}`],
    ["account", kind.noun === "order" ? "Card or account it was paid from" : "Account number", { maxlength: 40 }],
    ["limit", kind.noun === "order" ? "What it was worth, in ₹" : "Most they can receive in a month, in ₹", { inputmode: "decimal", maxlength: 14 }]];
  const billFields = (payees) => [["payee", "From", { options: payees.map((p) => [p.name, p.name]) }],
    ["reference", "Bill number", { maxlength: 40 }], ["amount", "Amount in ₹", { inputmode: "decimal", maxlength: 14 }]];
  const limitFields = (r) => [["review", "A person decides above, in ₹ a day", { inputmode: "numeric", value: r.review }],
    ["max", "Most in one payment, in ₹", { inputmode: "numeric", value: r.max }], ["daily", "Most in a day, in ₹", { inputmode: "numeric", value: r.daily }]];

  return { el, caller, number, cap, button, waitingItem, logRow, form, rulesView, payeeFields, billFields, limitFields };
}());
