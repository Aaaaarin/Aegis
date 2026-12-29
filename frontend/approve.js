"use strict";
(function () {
  const DATA = JSON.parse(document.getElementById("data").textContent);
  const $ = (id) => document.getElementById(id), { el, caller } = window.Desk, api = caller(DATA.api);

  function finished(title, note) {
    $("payment").hidden = true; $("title").textContent = title; $("note").replaceChildren(note || "");
  }
  function failed(e) {
    if (e.status === 401) finished("Sign in to answer this one.", el("a", { class: "go", href: "/#next=" + location.pathname, text: "Sign in" }));
    else if ([403, 404, 409].includes(e.status)) finished(e.message);
    else $("note").textContent = e.message;
  }
  async function answer(approve) {
    $("yes").disabled = $("no").disabled = true; $("note").textContent = "";
    try { finished((await api("", { approve })).message, "You can close this page."); }
    catch (e) { failed(e); }
    finally { $("yes").disabled = $("no").disabled = false; }
  }
  $("yes").addEventListener("click", () => answer(true));
  $("no").addEventListener("click", () => answer(false));

  api("").then((p) => {
    $("title").textContent = `Pay ${p.amount_text} to ${p.payee}?`;
    $("facts").replaceChildren(...[["Asked by", p.agent], ["For", p.reference], ["Goes to", p.account]]
      .filter(([, v]) => v).map(([k, v]) => el("div", {}, el("dt", { text: k }), el("dd", { text: v }))));
    $("why").textContent = p.why; $("payment").hidden = false;
  }).catch(failed);
}());
