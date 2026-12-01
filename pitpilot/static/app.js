"use strict";
const $ = (s, el = document) => el.querySelector(s);
const $$ = (s, el = document) => [...el.querySelectorAll(s)];
const esc = (s) => String(s ?? "").replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));
const fmt = (v) => (v === null || v === undefined ? "--" : Math.round(v) + "°");
let PIN = "";
let askedPin = false;
try { PIN = localStorage.getItem("pin") || ""; } catch (e) {}

let status = null;
let setpoints = [82, 93, 107, 121, 148, 176, 204, 232, 246, 260];
let currentRecipe = null;
let editingProgramId = null;

async function api(path, opts = {}) {
  const res = await fetch(path, {
    ...opts,
    headers: { "Content-Type": "application/json", "X-Token": PIN, ...(opts.headers || {}) },
    body: opts.body ? JSON.stringify(opts.body) : undefined,
  });
  if (!res.ok) {
    let msg = res.statusText;
    try { msg = (await res.json()).detail || msg; } catch (e) {}
    if (typeof msg !== "string") msg = JSON.stringify(msg);
    throw new Error(msg);
  }
  return res.json();
}

// ---------- navigazione ----------
$$("nav button").forEach((b) => b.addEventListener("click", () => {
  $$("nav button").forEach((x) => x.classList.toggle("active", x === b));
  $$(".view").forEach((v) => v.classList.toggle("active", v.id === b.dataset.v));
  if (b.dataset.v === "v-prog") loadPrograms();
  if (b.dataset.v === "v-rec") loadRecipes();
  if (b.dataset.v === "v-log") { loadEvents(); loadSettings(); loadCallSettings(); }
}));
function go(view) { $(`nav button[data-v="${view}"]`).click(); }

// ---------- descrizione fasi ----------
function describe(p) {
  const c = [];
  if (p.probe_target_c != null) c.push(`al cuore ${p.probe_target_c}° (sonda ${p.probe})`);
  if (p.duration_min != null) {
    const h = Math.floor(p.duration_min / 60), m = Math.round(p.duration_min % 60);
    c.push(`${h ? h + " h " : ""}${m ? m + " min" : ""}`.trim() + (p.count_from_reached ? " da quando è in temperatura" : ""));
  }
  if (p.wait_confirm) c.push("non confermi tu");
  return `${p.grill_temp_c}° · ` + (c.length ? "finché " + c.join(" oppure ") : "cambio temperatura");
}

// ---------- cottura ----------
async function refresh() {
  try {
    status = await api("/api/status");
  } catch (e) {
    const badPin = e.message.includes("PIN");
    $("#conn").textContent = badPin ? (PIN ? "PIN errato" : "Inserisci il PIN") : "Server non raggiungibile";
    $("#conn").className = "pill bad";
    if (badPin && !askedPin) { askedPin = true; go("v-log"); $("#pin").focus(); }
    return;
  }
  if (status.setpoints_c && status.setpoints_c.length) setpoints = status.setpoints_c;
  const g = status.grill;
  $("#conn").textContent = g.connected ? (g.on ? "Grill acceso" : "Grill spento") : "Grill offline";
  $("#conn").className = "pill " + (g.connected ? "ok" : "bad");
  $("#grillTemp").textContent = fmt(g.grill_c);
  $("#setTemp").textContent = fmt(g.set_c);
  $("#p1").textContent = fmt(g.probes_c["1"]);
  $("#p2").textContent = fmt(g.probes_c["2"]);
  $("#alarms").innerHTML = g.errors.map((e) => `<div class="alarm">⚠️ ${esc(e)}</div>`).join("");

  const prog = status.program;
  const running = ["running", "waiting_confirm"].includes(status.status);
  $("#runBox").classList.toggle("hidden", !prog || status.status === "idle");
  $("#manualLabel").textContent = running ? "Cambia la temperatura del grill" : "Nessuna cottura automatica in corso";
  $("#manualHint").textContent = running
    ? "Vale fino alla prossima fase, poi il programma riprende con le sue temperature."
    : "Per una cottura a fasi crea un programma o importa una ricetta.";
  $("#p1t").textContent = ""; $("#p2t").textContent = "";
  renderProbeAlarms(status.probe_alarms || {});
  renderLowAlarm(status.low_alarm || {}, g);
  if (prog) {
    const ph = prog.phases[status.phase_idx];
    const label = { running: "In corso", waiting_confirm: "Aspetta te", done: "Finita", stopped: "Interrotta" }[status.status] || "";
    $("#runName").textContent = `${prog.name} · ${label}`;
    $("#phaseName").textContent = running ? `Fase ${status.phase_idx + 1}/${prog.phases.length}: ${ph.name}` : (status.status === "done" ? "Cottura finita 🎉" : "Cottura interrotta");
    let cond = running ? describe(ph) : "";
    if (running && status.phase_remaining_min != null) {
      const r = Math.round(status.phase_remaining_min);
      cond += ` · mancano ${Math.floor(r / 60) ? Math.floor(r / 60) + " h " : ""}${r % 60} min`;
      if (ph.count_from_reached && !status.reached_at) cond += " (il tempo parte quando il grill è in temperatura)";
    }
    if (running && status.override_c != null) cond += ` · ✋ impostato a mano: ${status.override_c}°`;
    else if (running && status.setpoint_c !== ph.grill_temp_c) cond += ` · il grill usa ${status.setpoint_c}°`;
    if (running && !status.setpoint_ok) cond += " · ⚠️ temperatura non ancora inviata";
    $("#phaseCond").textContent = cond;
    $("#phaseNote").textContent = running ? ph.note || "" : "";
    if (running && ph.probe_target_c != null) $(`#p${ph.probe}t`).textContent = `obiettivo ${ph.probe_target_c}°`;
    const waiting = status.status === "waiting_confirm" || (running && ph.wait_confirm);
    $("#btnConfirm").classList.toggle("hidden", !waiting);
    $("#btnSkip").classList.toggle("hidden", !running);
    $("#btnStop").classList.toggle("hidden", !running);
    $("#timeline").innerHTML = prog.phases.map((p, i) => {
      const cls = i < status.phase_idx || status.status === "done" ? "done" : i === status.phase_idx && running ? "cur" : "";
      return `<li class="${cls}">${esc(p.name)} — ${esc(describe(p))}</li>`;
    }).join("");
  }
  fillTempSelect($("#manualTemp"), g.set_c);
  drawChart();
}

function fillTempSelect(sel, value) {
  if (sel.options.length === setpoints.length && document.activeElement === sel) return;
  const cur = sel.value || value;
  sel.innerHTML = setpoints.map((t) => `<option value="${t}">${t} °C</option>`).join("");
  if (cur != null) {
    const best = setpoints.reduce((a, b) => (Math.abs(b - cur) < Math.abs(a - cur) ? b : a), setpoints[0]);
    sel.value = best;
  }
}

async function drawChart() {
  let h;
  try { h = await api("/api/history"); } catch (e) { return; }
  const svg = $("#chart");
  if (h.length < 2) { svg.innerHTML = `<text x="180" y="95" fill="#a8998c" text-anchor="middle" font-size="12">Il grafico appare dopo qualche minuto</text>`; return; }
  const W = 360, H = 180, t0 = h[0].t, t1 = h[h.length - 1].t;
  const vals = h.flatMap((r) => [r.grill, r.set, r.p1, r.p2]).filter((v) => v != null);
  const lo = Math.min(0, ...vals), hi = Math.max(...vals) + 10;
  const x = (t) => ((t - t0) / Math.max(1, t1 - t0)) * W;
  const y = (v) => H - ((v - lo) / (hi - lo)) * H;
  const line = (k, color, dash) => {
    const pts = h.filter((r) => r[k] != null).map((r) => `${x(r.t).toFixed(1)},${y(r[k]).toFixed(1)}`).join(" ");
    return pts ? `<polyline points="${pts}" fill="none" stroke="${color}" stroke-width="2" ${dash ? 'stroke-dasharray="4 4"' : ""} vector-effect="non-scaling-stroke"/>` : "";
  };
  const grid = [50, 100, 150, 200, 250].filter((v) => v < hi).map((v) => `<line x1="0" x2="${W}" y1="${y(v)}" y2="${y(v)}" stroke="#3a3029" vector-effect="non-scaling-stroke"/><text x="2" y="${y(v) - 2}" fill="#a8998c" font-size="9">${v}°</text>`).join("");
  svg.innerHTML = grid + line("set", "#8a7cff", true) + line("grill", "#ff7a2f") + line("p1", "#ffd166") + line("p2", "#4cc9f0");
}

// ---------- allarme grill freddo ----------
function renderLowAlarm(la, g) {
  const t = la.target_c;
  $("#lowRing").classList.toggle("hidden", !la.ringing);
  if (la.ringing) $("#lowRingText").textContent = `Grill a ${g.grill_c != null ? Math.round(g.grill_c) : "--"} °C, sotto i ${Math.round(t)} °C. Ti sto chiamando ogni minuto.` + (la.call_error ? ` ⚠️ La chiamata non parte: ${la.call_error}` : "");
  let info;
  if (t == null) info = "Se il grill scende sotto questa temperatura ti chiamo su Telegram ogni minuto finché non premi «Ho visto». Si attiva solo dopo che il grill ha superato la soglia.";
  else if (la.acked) info = `🔕 Sotto ${Math.round(t)} °C: chiamate spente, riparto quando il grill torna sopra.`;
  else if (la.armed) info = `📞 Attivo: ti chiamo se il grill scende sotto ${Math.round(t)} °C.`;
  else info = `⏳ Impostato a ${Math.round(t)} °C: si attiva quando il grill supera questa temperatura.`;
  if (la.call_error && !la.ringing) info += ` ⚠️ Ultima chiamata non riuscita: ${la.call_error}`;
  $("#lowInfo").textContent = info;
}
async function setLowAlarm(target) {
  try { await api("/api/low-alarm", { method: "POST", body: { target_c: target } }); refresh(); }
  catch (e) { alert(e.message); }
}
$("#btnLow").addEventListener("click", () => {
  const t = +$("#lowTemp").value;
  if (!t || t < 50 || t > 260) return alert("Scrivi una temperatura tra 50 e 260 °C");
  setLowAlarm(t); $("#lowTemp").value = "";
});
$("#btnLowOff").addEventListener("click", () => setLowAlarm(null));
$("#btnLowAck").addEventListener("click", () => api("/api/low-alarm/ack", { method: "POST" }).then(refresh).catch((e) => alert(e.message)));

// ---------- chiamata d'allarme (impostazioni) ----------
async function loadCallSettings() {
  try { const c = await api("/api/call/settings"); $("#tgUser").value = c.telegram_user || ""; } catch (e) {}
}
$("#btnTg").addEventListener("click", async () => {
  try {
    const c = await api("/api/call/settings", { method: "POST", body: { telegram_user: $("#tgUser").value } });
    $("#tgUser").value = c.telegram_user; $("#callMsg").textContent = "✅ Salvato. Ora premi «Prova chiamata».";
  } catch (e) { $("#callMsg").textContent = "⚠️ " + e.message; }
});
$("#btnCallTest").addEventListener("click", async () => {
  $("#callMsg").textContent = "Chiamo… (può volerci fino a un minuto)";
  try { await api("/api/call/test", { method: "POST" }); $("#callMsg").textContent = "✅ Chiamata partita: dovrebbe squillare Telegram."; }
  catch (e) { $("#callMsg").textContent = "⚠️ " + e.message; }
});

// ---------- avvisi sonda ----------
const PA_HINT = "Ti mando una notifica quando la sonda arriva alla temperatura (e una quando mancano 5 °C).";
function renderProbeAlarms(pa) {
  const keys = Object.keys(pa);
  const box = $("#paList");
  if (!keys.length) { box.textContent = PA_HINT; return; }
  box.innerHTML = keys.map((k) => `🔔 Sonda ${k} → ${Math.round(pa[k])} °C <button class="link" data-pa="${k}">togli</button>`).join("<br>");
  box.querySelectorAll("[data-pa]").forEach((b) => b.addEventListener("click", () => setProbeAlarm(+b.dataset.pa, null)));
}
async function setProbeAlarm(probe, target) {
  try {
    const r = await api("/api/probe-alarm", { method: "POST", body: { probe, target_c: target } });
    renderProbeAlarms(r.probe_alarms);
  } catch (e) { alert(e.message); }
}
$("#btnPa").addEventListener("click", () => {
  const t = +$("#paTemp").value;
  if (!t || t < 20 || t > 120) return alert("Scrivi una temperatura tra 20 e 120 °C");
  setProbeAlarm(+$("#paProbe").value, t);
  $("#paTemp").value = "";
});

$("#btnManual").addEventListener("click", async () => {
  try { await api("/api/grill/temp", { method: "POST", body: { temp_c: +$("#manualTemp").value } }); refresh(); }
  catch (e) { alertMsg(e.message); }
});
$("#btnConfirm").addEventListener("click", () => api("/api/cook/confirm", { method: "POST" }).then(refresh).catch((e) => alertMsg(e.message)));
$("#btnSkip").addEventListener("click", () => { if (confirm("Saltare la fase corrente?")) api("/api/cook/skip", { method: "POST" }).then(refresh); });
$("#btnStop").addEventListener("click", async () => {
  if (!confirm("Interrompere la cottura automatica?")) return;
  const off = confirm("Vuoi anche spegnere il grill?\nOK = spegni, Annulla = resta acceso alla temperatura attuale");
  await api("/api/cook/stop", { method: "POST", body: { turn_off: off } }).catch((e) => alertMsg(e.message));
  refresh();
});

function alertMsg(m) { window.alert(m); }

// ---------- editor programmi ----------
function addPhase(p = {}) {
  const el = $("#tplPhase").content.firstElementChild.cloneNode(true);
  $(".pname", el).value = p.name || "";
  fillTempSelect($(".ptemp", el), p.grill_temp_c ?? 107);
  $(".cProbe", el).checked = p.probe_target_c != null;
  $(".ptarget", el).value = p.probe_target_c ?? "";
  $(".pprobe", el).value = String(p.probe || 1);
  $(".cTime", el).checked = p.duration_min != null;
  if (p.duration_min != null) { $(".ph", el).value = Math.floor(p.duration_min / 60); $(".pm", el).value = Math.round(p.duration_min % 60); }
  $(".pfrom", el).checked = !!p.count_from_reached;
  $(".cConfirm", el).checked = !!p.wait_confirm;
  $(".pnote", el).value = p.note || "";
  $(".x", el).addEventListener("click", () => { el.remove(); renumber(); });
  $("#phases").appendChild(el);
  renumber();
}
function renumber() { $$("#phases .phase").forEach((el, i) => ($(".pnum", el).textContent = `Fase ${i + 1}`)); }

function readProgram() {
  const phases = $$("#phases .phase").map((el, i) => {
    const mins = (+$(".ph", el).value || 0) * 60 + (+$(".pm", el).value || 0);
    return {
      name: $(".pname", el).value.trim() || `Fase ${i + 1}`,
      grill_temp_c: +$(".ptemp", el).value,
      probe: +$(".pprobe", el).value,
      probe_target_c: $(".cProbe", el).checked && $(".ptarget", el).value ? +$(".ptarget", el).value : null,
      duration_min: $(".cTime", el).checked && mins > 0 ? mins : null,
      count_from_reached: $(".pfrom", el).checked,
      wait_confirm: $(".cConfirm", el).checked,
      note: $(".pnote", el).value.trim(),
    };
  });
  if (!phases.length) throw new Error("Aggiungi almeno una fase");
  return { name: $("#progName").value.trim() || "Cottura", phases, end_action: $("#endAction").value, keep_warm_c: 82 };
}

function loadIntoEditor(prog, id = null) {
  editingProgramId = id;
  $("#progName").value = prog.name || "";
  $("#phases").innerHTML = "";
  prog.phases.forEach(addPhase);
  $("#endAction").value = prog.end_action || "off";
}

$("#btnNewProg").addEventListener("click", () => loadIntoEditor({ name: "", phases: [{}] }));
$("#btnAddPhase").addEventListener("click", () => addPhase({}));
$("#btnSaveProg").addEventListener("click", async () => {
  try {
    const r = await api("/api/programs" + (editingProgramId ? `?id=${editingProgramId}` : ""), { method: "POST", body: readProgram() });
    editingProgramId = r.id; loadPrograms();
  } catch (e) { alertMsg(e.message); }
});
$("#btnStartProg").addEventListener("click", async () => {
  try { await startProgram(readProgram()); } catch (e) { alertMsg(e.message); }
});
async function startProgram(prog) {
  if (!confirm(`Avviare "${prog.name}"?\nIl grill deve essere già acceso dal pannello.`)) return;
  await api("/api/cook/start", { method: "POST", body: prog });
  go("v-cook"); refresh();
}

async function loadPrograms() {
  const list = await api("/api/programs").catch(() => []);
  $("#progList").innerHTML = list.length ? "" : "<li><small>Nessun programma salvato</small></li>";
  list.forEach((p) => {
    const li = document.createElement("li");
    li.innerHTML = `<span>${esc(p.name)}<br><small>${p.phases.length} fasi</small></span><span class="row"><button class="e">Apri</button><button class="d danger">✕</button></span>`;
    $(".e", li).onclick = () => { loadIntoEditor(p, p.id); window.scrollTo(0, 0); };
    $(".d", li).onclick = async () => { if (confirm("Eliminare il programma?")) { await api(`/api/programs/${p.id}`, { method: "DELETE" }); loadPrograms(); } };
    $("#progList").appendChild(li);
  });
}

// ---------- ricette ----------
$("#btnParse").addEventListener("click", async () => {
  const body = { url: $("#recUrl").value.trim(), text: $("#recText").value.trim() };
  $("#parseMsg").textContent = "Sto leggendo la ricetta… (circa 20–60 secondi)";
  $("#btnParse").disabled = true;
  try {
    showRecipe(await api("/api/recipes/parse", { method: "POST", body }), null);
    $("#parseMsg").textContent = "";
  } catch (e) { $("#parseMsg").textContent = "⚠️ " + e.message; }
  $("#btnParse").disabled = false;
});

function showRecipe(r, id) {
  currentRecipe = { ...r, _id: id };
  $("#recipeBox").classList.remove("hidden");
  $("#recTitle").textContent = r.title;
  $("#recWarn").innerHTML = (r.warnings || []).map((w) => `<div class="warn">⚠️ ${esc(w)}</div>`).join("");
  $("#recFactor").value = 1;
  renderIngredients();
  $("#recSteps").innerHTML = (r.prep_steps || []).map((s) => `<li>${esc(s.text)}${s.phase_index != null ? `<span class="tag">fase ${s.phase_index + 1}</span>` : ""}</li>`).join("");
  $("#recPhases").innerHTML = r.program.phases.map((p) => `<li>${esc(p.name)} — ${esc(describe(p))}${p.note ? `<br><small>${esc(p.note)}</small>` : ""}</li>`).join("");
  $("#recipeBox").scrollIntoView({ behavior: "smooth" });
}
function renderIngredients() {
  const f = +$("#recFactor").value || 1, r = currentRecipe;
  const serv = [];
  if (r.servings) serv.push(`${+(r.servings * f).toFixed(1)} porzioni`);
  if (r.main_weight_kg) serv.push(`${+(r.main_weight_kg * f).toFixed(2)} kg di carne`);
  $("#recServ").textContent = serv.join(" · ");
  $("#recIng").innerHTML = (r.ingredients || []).map((i) => {
    const q = i.quantity != null ? `${+(i.quantity * f).toFixed(2)} ${esc(i.unit)} ` : "";
    return `<li>${q}<b>${esc(i.name)}</b>${i.note ? ` <small>${esc(i.note)}</small>` : ""}</li>`;
  }).join("");
}
$("#recFactor").addEventListener("input", renderIngredients);
$("#btnRecEdit").addEventListener("click", () => { loadIntoEditor(currentRecipe.program); go("v-prog"); });
$("#btnRecSave").addEventListener("click", async () => {
  const { _id, ...rec } = currentRecipe;
  const r = await api("/api/recipes" + (_id ? `?id=${_id}` : ""), { method: "POST", body: rec }).catch((e) => alertMsg(e.message));
  if (r) { currentRecipe._id = r.id; loadRecipes(); }
});
$("#btnRecStart").addEventListener("click", () => startProgram(currentRecipe.program).catch((e) => alertMsg(e.message)));
async function loadRecipes() {
  const list = await api("/api/recipes").catch(() => []);
  $("#recList").innerHTML = list.length ? "" : "<li><small>Nessuna ricetta salvata</small></li>";
  list.forEach((r) => {
    const li = document.createElement("li");
    li.innerHTML = `<span>${esc(r.title)}</span><span class="row"><button class="e">Apri</button><button class="d danger">✕</button></span>`;
    $(".e", li).onclick = () => { const { id, ...rec } = r; showRecipe(rec, id); };
    $(".d", li).onclick = async () => { if (confirm("Eliminare la ricetta?")) { await api(`/api/recipes/${r.id}`, { method: "DELETE" }); loadRecipes(); } };
    $("#recList").appendChild(li);
  });
}

// ---------- registro e notifiche ----------
async function loadEvents() {
  const ev = await api("/api/events").catch(() => []);
  $("#events").innerHTML = ev.map((e) => `<li>${e.level === "alarm" ? "⚠️ " : e.level === "action" ? "👉 " : ""}<b>${esc(e.title)}</b> <small>${new Date(e.t * 1000).toLocaleString("it-IT", { hour: "2-digit", minute: "2-digit", day: "2-digit", month: "2-digit" })}</small><br><small>${esc(e.body)}</small></li>`).join("") || "<li><small>Ancora niente</small></li>";
}

function b64ToBytes(b64) {
  const pad = "=".repeat((4 - (b64.length % 4)) % 4);
  const raw = atob((b64 + pad).replace(/-/g, "+").replace(/_/g, "/"));
  return Uint8Array.from([...raw].map((c) => c.charCodeAt(0)));
}
$("#btnPush").addEventListener("click", async () => {
  try {
    if (!("serviceWorker" in navigator) || !("PushManager" in window)) throw new Error("Questo browser non supporta le notifiche. Su iPhone aggiungi l'app alla schermata Home e aprila da lì (serve HTTPS).");
    const perm = await Notification.requestPermission();
    if (perm !== "granted") throw new Error("Permesso negato: abilitalo in Impostazioni → Notifiche");
    const reg = await navigator.serviceWorker.ready;
    const { key } = await api("/api/push/key");
    const sub = await reg.pushManager.subscribe({ userVisibleOnly: true, applicationServerKey: b64ToBytes(key) });
    await api("/api/push/subscribe", { method: "POST", body: sub.toJSON() });
    $("#pushMsg").textContent = "✅ Notifiche attive su questo dispositivo";
  } catch (e) { $("#pushMsg").textContent = "⚠️ " + e.message; }
});
$("#btnPushTest").addEventListener("click", () => api("/api/push/test", { method: "POST" }).then(() => ($("#pushMsg").textContent = "Notifica di prova inviata")).catch((e) => ($("#pushMsg").textContent = "⚠️ " + e.message)));
// ---------- impostazioni ----------
function toggleTransportFields() {
  const t = $("#sTransport").value;
  $("#sHostBox").classList.toggle("hidden", t !== "http");
  $("#sBleBox").classList.toggle("hidden", t !== "ble");
}
$("#sTransport").addEventListener("change", toggleTransportFields);
async function loadSettings() {
  let s;
  try { s = await api("/api/settings"); } catch (e) { $("#settingsMsg").textContent = "⚠️ " + e.message; return; }
  $("#sTransport").value = s.transport; $("#sGrillId").value = s.grill_id; $("#sModel").value = s.model;
  $("#sHost").value = s.host; $("#sBle").value = s.ble_address;
  $("#sGrillPw").value = ""; $("#sGrillPw").placeholder = s.has_grill_password ? "Già inserita (lascia vuoto per non cambiarla)" : "";
  $("#sKey").value = ""; $("#sKey").placeholder = s.has_anthropic_key ? "Già inserita (lascia vuoto per non cambiarla)" : "sk-ant-…";
  toggleTransportFields();
}
$("#btnSettings").addEventListener("click", async () => {
  const body = {
    transport: $("#sTransport").value, grill_id: $("#sGrillId").value, model: $("#sModel").value || "PB1150G/GW",
    host: $("#sHost").value, ble_address: $("#sBle").value,
    grill_password: $("#sGrillPw").value || null, anthropic_key: $("#sKey").value || null,
  };
  try {
    await api("/api/settings", { method: "POST", body });
    $("#settingsMsg").textContent = "✅ Salvate. Il collegamento al grill può richiedere qualche secondo.";
    loadSettings(); setTimeout(refresh, 3000);
  } catch (e) { $("#settingsMsg").textContent = "⚠️ " + e.message; }
});

$("#pin").value = PIN;
$("#btnPin").addEventListener("click", async () => {
  PIN = $("#pin").value.trim(); try { localStorage.setItem("pin", PIN); } catch (e) {}
  askedPin = true; await refresh();
  if (!$("#conn").classList.contains("bad")) { loadSettings(); go("v-cook"); }
});
$("#conn").addEventListener("click", () => { if ($("#conn").classList.contains("bad")) { go("v-log"); $("#pin").focus(); } });

if ("serviceWorker" in navigator) navigator.serviceWorker.register("/sw.js").catch(() => {});
loadIntoEditor({ name: "", phases: [{}] });
refresh();
setInterval(refresh, 10000);
document.addEventListener("visibilitychange", () => { if (!document.hidden) refresh(); });
