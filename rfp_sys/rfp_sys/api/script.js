const STAGES = ["ingest","chunk","index","requirements","generate","assemble"];
const STAGE_TEXT = {
  ingest: "Reading the RFP",
  chunk: "Splitting it into sections",
  index: "Building the search index",
  requirements: "Extracting requirements with the LLM (the slowest step)",
  generate: "Writing the proposal",
  assemble: "Building the Word file"
};
const $ = s => document.querySelector(s);
const el = (tag, cls, text) => { const e = document.createElement(tag); if (cls) e.className = cls; if (text != null) e.textContent = text; return e; };

/* "Follow progress" pauses as soon as you scroll by hand (wheel, touch or keys), so the page never jumps away
   from the heading you are reading. Tick the box again to follow the writing. */
function pauseFollow() {
  const f = $("#follow");
  if (f.checked) { f.checked = false; $("#ftxt").textContent = "Follow progress (paused: you scrolled; tick to resume)"; }
}
["wheel", "touchmove"].forEach(ev => window.addEventListener(ev, pauseFollow, {passive: true}));
window.addEventListener("keydown", e => {
  if (["ArrowUp", "ArrowDown", "PageUp", "PageDown", "Home", "End", " "].includes(e.key) &&
      !/^(INPUT|TEXTAREA|BUTTON)$/.test((e.target || {}).tagName || "")) pauseFollow();
});
$("#follow").addEventListener("change", () => { $("#ftxt").textContent = "Follow progress"; });

let job = null, next = 0, timer = null, running = false, lastStage = null;
let lastInfo = null, lastRun = {state: "idle"};
const TIMES = {};        // subsection id -> {from: server seconds when this heading's turn began, secs: how long it took}
let lastTs = null;       // server time of the previous finished heading (or of run start)
const CT = {};           // stage -> {t0, t1} as seen by this page (used only when the manifest has no times)
let curStage = null;

/* 45s, 3m 12s, 1h 05m */
function fmt(sec) {
  sec = Math.max(0, Math.round(sec));
  if (sec < 60) return sec + "s";
  const m = Math.floor(sec / 60), s = sec % 60;
  if (m < 60) return m + "m " + String(s).padStart(2, "0") + "s";
  return Math.floor(m / 60) + "h " + String(m % 60).padStart(2, "0") + "m";
}
const nowS = () => Date.now() / 1000;
function iso(t) { const v = t ? Date.parse(t) : NaN; return isNaN(v) ? null : v / 1000; }

/* Time of one pipeline step: from the job manifest (started_at / finished_at); otherwise what this page watched. */
function stageSecs(st, m, run) {
  const live = run.state === "running" && run.stage === st;
  const a = iso(m && m.started_at), b = iso(m && m.finished_at);
  if (a != null && b != null && m.status !== "running" && b >= a) return b - a;
  if (a != null && live) return nowS() - a;
  const c = CT[st];
  if (c && c.t0 != null) return (c.t1 != null ? c.t1 : (live ? nowS() : null)) - c.t0;
  return null;
}
function trackStages(run) {
  const t = nowS(), st = run.state === "running" ? run.stage : null;
  if (curStage && curStage !== st && CT[curStage] && CT[curStage].t1 == null) CT[curStage].t1 = t;
  if (st && (!CT[st] || CT[st].t1 != null)) CT[st] = {t0: t, t1: null};
  curStage = st;
}
function totalSecs(info, run) {
  if (run.started_at) return (run.state === "running" ? nowS() : (run.finished_at || nowS())) - run.started_at;
  let sum = 0, any = false;
  STAGES.forEach(st => { const v = stageSecs(st, info && info[st], run); if (v != null && info && info[st] && info[st].status === "done") { sum += v; any = true; } });
  return any ? sum : null;
}
function renderTimes() {
  const total = lastInfo ? totalSecs(lastInfo, lastRun) : null;
  $("#ttotal").textContent = total != null ? "total " + fmt(total) : "";
  if (lastInfo) chips(lastInfo, lastRun);
  order.forEach(id => { const s = S[id]; if (s && s.state === "writing") { setTm(id); setThink(id); } });
}
setInterval(renderTimes, 1000);

/* Words shown while the model is working and no text has arrived yet (like "Analyzing", "Thinking").
   The first heading text is waited for through these phases; between two batches of one heading it is "Thinking". */
const THINK_FIRST = ["Analyzing the requirements", "Reading the RFP excerpts", "Thinking"];
function thinkWord(s) {
  const secs = s.wait != null ? nowS() - s.wait : 0;
  const words = s.hadLive ? ["Thinking about the next part"] : THINK_FIRST;
  return words[Math.min(words.length - 1, Math.floor(secs / 4))] + (secs >= 3 ? "  \u00b7  " + fmt(secs) : "");
}
function thinkEl(s) {
  if (s.wait == null) s.wait = nowS();
  const d = el("div", "think"), dots = el("span", "d"), tt = el("span", "tt", thinkWord(s));
  dots.append(el("i"), el("i"), el("i")); d.append(dots, tt); d.setAttribute("role", "status");
  s.tt = tt; return d;
}
function setThink(id) {
  const s = S[id]; if (!s || !s.tt || !s.tt.isConnected) return;
  const t = thinkWord(s); if (s.tt.textContent !== t) s.tt.textContent = t;
}

/* time shown next to a heading: "took 1m 12s" once written, a running clock while it is being written */
function setTm(id) {
  const s = S[id]; if (!s || !s.tm) return;
  const t = TIMES[id]; let txt = "";
  if (s.state === "done" && t && t.secs != null) txt = "took " + fmt(t.secs);
  else if (s.state === "writing" && t && t.from != null) txt = fmt(nowS() - t.from);
  if (s.tm.firstChild.nodeValue !== txt) s.tm.firstChild.nodeValue = txt;
}
/* learn heading times from a list of events (page opened after the run, or events replayed) */
function learnTimes(events) {
  let from = 0; events.forEach((e, i) => { if (e.type === "run_start") from = i; });
  lastTs = null;
  events.slice(from).forEach(noteTime);
}
function noteTime(e) {
  if (e.type === "run_start") lastTs = e.ts;
  else if (e.type === "subsection_start") TIMES[e.sub] = {from: lastTs != null ? lastTs : e.ts, secs: null};
  else if (e.type === "subsection_done") { const t = TIMES[e.sub] || (TIMES[e.sub] = {from: lastTs != null ? lastTs : e.ts}); t.secs = e.ts - t.from; lastTs = e.ts; }
  else if (e.type === "subsection_cached") { delete TIMES[e.sub]; lastTs = e.ts; }
}
let S = {};              // subsection id -> {title, state, kb, paras, shown:Set, node, badge, body}
let order = [];

/* ------------------------------------------------------------ upload */
const fileIn = $("#file"), go = $("#go"), drop = $("#drop");
function pick(f) {
  if (!f) return;
  if (!/\.pdf$/i.test(f.name)) { $("#fname").textContent = "Only PDF files are supported"; go.disabled = true; return; }
  fileIn.files = fileIn.files.length && fileIn.files[0] === f ? fileIn.files : fileIn.files;
  window.chosen = f; $("#fname").textContent = f.name + "  (" + (f.size / 1048576).toFixed(1) + " MB)"; go.disabled = false;
}
fileIn.addEventListener("change", () => pick(fileIn.files[0]));
["dragenter","dragover"].forEach(ev => drop.addEventListener(ev, e => { e.preventDefault(); drop.classList.add("over"); }));
["dragleave","drop"].forEach(ev => drop.addEventListener(ev, e => { e.preventDefault(); drop.classList.remove("over"); }));
drop.addEventListener("drop", e => pick(e.dataTransfer.files[0]));

go.addEventListener("click", async () => {
  if (!window.chosen) return;
  go.disabled = true; showError("");
  try {
    const fd = new FormData();
    fd.append("rfp", window.chosen);
    fd.append("name", window.chosen.name.replace(/\.pdf$/i, ""));
    const r = await fetch("/jobs", {method: "POST", body: fd});
    if (!r.ok) throw new Error((await r.json()).detail || "Upload failed");
    const j = await r.json();
    await attach(j.job_id);
    await startPipeline();
  } catch (e) { go.disabled = false; showError(e.message); }
});

async function startPipeline() {
  const r = await fetch("/jobs/" + job + "/pipeline", {method: "POST", headers: {"Content-Type": "application/json"}, body: "{}"});
  if (!r.ok) { showError((await r.json()).detail || "Could not start"); return false; }
  showError(""); poll(); return true;
}
$("#retry").addEventListener("click", startPipeline);
$("#cont").addEventListener("click", startPipeline);
$("#newbtn").addEventListener("click", () => { location.href = "/stage1/"; });   // new RFPs are uploaded and evaluated in Stage 1

function showError(msg) {
  $("#err").style.display = msg ? "block" : "none"; $("#errtext").textContent = msg || "";
}

/* ------------------------------------------------------------ document */
async function loadOutline() {
  const r = await fetch("/jobs/" + job + "/outline");
  if (!r.ok) throw new Error("Cannot load the proposal outline");
  return r.json();
}

function buildDoc(outline) {
  const doc = $("#doc"); doc.textContent = ""; S = {}; order = [];
  outline.sections.forEach(sec => {
    const h2 = el("h2", "sec"); h2.append(el("span", "sn", sec.id + "."), document.createTextNode(" " + sec.title)); doc.append(h2);
    if (sec.kb.length) {
      const b = el("div"); sec.kb.forEach((t, i) => b.append(para(t, "kb", "sk" + i, {shown: new Set(), hadLive: true}, null))); doc.append(b);
    }
    if (sec.manual) {
      const m = el("div", "manual"); m.append(el("mark", null, sec.placeholder || "Design samples are added by you in the final document."));
      doc.append(m); return;
    }
    sec.subsections.forEach(sub => {
      const node = el("div", "sub"); node.id = "s" + sub.id;
      const h = el("h3"); h.append(el("span", "num", sub.id), document.createTextNode(sub.title));
      const badge = el("span", "badge", "Waiting"); const tm = el("span", "tm"); tm.append(document.createTextNode(""));
      const rd = el("button", "rd", "\u21bb Redo"); rd.type = "button"; rd.title = "Write this heading again (only this heading)";
      rd.addEventListener("click", () => redoHeading(sub.id)); h.append(badge, tm, rd);
      const body = el("div"), pv = el("div", "pv"); node.append(h, body, pv); doc.append(node);
      S[sub.id] = {title: sub.title, state: "pending", kb: sub.kb, held: sub.held || [], unused: sub.unused || 0,
                   paras: [], shown: new Set(), node, badge, tm, rd, body, pv, live: false, hadLive: false};
      order.push(sub.id);
      if (sub.saved) { S[sub.id].state = "done"; S[sub.id].paras = sub.paragraphs; }
    });
  });
  order.forEach(paint);
  $("#legend").style.display = "flex";
}

function skeleton(live) { const d = el("div", "sk" + (live ? " live" : "")); d.append(el("span"), el("span"), el("span")); return d; }

/* Example values shown next to a [VENDOR TO CONFIRM]: they only show the form of the answer, SCS writes its own.
   Keep in step with VENDOR_HINTS in proposal.py. */
const VENDOR_HINTS = [
  [/retention/i, "7 years after the record is closed"], [/backup/i, "daily incremental, weekly full"],
  [/\bRTO\b|recovery time/i, "4 hours"], [/\bRPO\b|recovery point/i, "15 minutes"],
  [/uptime|availability/i, "99.5% per month"], [/response[- ]time/i, "under 3 seconds for 95% of requests"],
  [/latency/i, "under 200 ms"], [/throughput/i, "100 transactions per second"],
  [/concurrent|number of users/i, "500 concurrent users"],
  [/experience|project|client|reference|certif|team|staff/i, "the exact names, numbers and dates SCS can prove"],
  [/design|mock|screen/i, "attach the approved screen designs"]
];
function vendorHint(marker) {
  for (const [rx, ex] of VENDOR_HINTS) if (rx.test(marker)) return 'change this to your value, e.g. "' + ex + '"';
  return "change this to your value (write the exact figure or name)";
}

function para(text, cls, key, s, p) {
  if (text && typeof text === "object") { p = p || text; text = text.text; }   // approved text can arrive as {text, kind}
  const kind = p && p.kind;
  if (kind === "table" && p.rows) {                                                       // approved table: a real table
    const w = el("div", "tblwrap"), t = el("table", "kbt");
    p.rows.forEach((r, i) => { const tr = el("tr"); r.forEach(c => tr.append(el(i === 0 ? "th" : "td", null, c))); t.append(tr); });
    w.append(t); return w;
  }
  const d = el("div", "p " + cls + (kind === "heading" ? " mod" : kind === "list" ? " li" : ""));
  if (kind === "heading") { d.setAttribute("role", "heading"); d.setAttribute("aria-level", "4"); }
  if (kind === "list" && p.level > 1) d.classList.add("li" + Math.min(p.level, 3));      // second / third level bullet
  text.split(/(\[VENDOR TO CONFIRM[^\]]*\])/).forEach(t => {
    if (!t) return;
    if (t.startsWith("[VENDOR TO CONFIRM")) { d.append(el("mark", null, t)); d.append(el("span", "vch", "  \u2190 " + vendorHint(t))); }
    else d.append(document.createTextNode(t));
  });
  if (p && p.refs) d.append(el("span", "ref", p.refs));
  if (p && p.flags) p.flags.forEach(f => d.append(el("span", "flag", "review: " + f)));
  if (!s.shown.has(key)) { if (!s.hadLive) d.classList.add("reveal"); s.shown.add(key); }   // text already seen as live preview must not fade in again
  return d;
}

function paint(id) {
  const s = S[id]; if (!s) return;
  const body = s.body; body.textContent = ""; setTm(id);
  if (s.rd) s.rd.style.display = (s.state === "done" && !running) ? "inline-block" : "none";
  if (s.state === "pending") { body.append(skeleton(false)); s.badge.className = "badge"; s.badge.textContent = "Waiting"; return; }
  s.kb.forEach((t, i) => body.append(para(t, "kb", "k" + i, s, null)));
  s.paras.forEach((p, i) => body.append(para(p.text, "gen", "g" + i, s, p)));
  (s.held || []).forEach(h => {
    const d = el("div", "hold"); d.append(el("b", null, "Approved text held back until you confirm it: "),
      document.createTextNode("\u201c" + h.text + "\u2026\u201d" + (h.note ? "  " + h.note : "")));
    body.append(d);
  });
  if (s.unused) body.append(el("div", "unused", s.unused + " approved SCS paragraph group(s) not used: the RFP does not mention their topic."));
  if (s.state === "writing") {
    if (!s.live) { body.append(thinkEl(s)); if (!s.hadLive) body.append(skeleton(true)); }   // words (+ shimmer before the first text of this heading)
    s.badge.className = "badge writing"; s.badge.textContent = "Writing...";
  } else {
    const k = s.kb.length > 0, g = s.paras.length > 0;
    if (!k && !g) body.append(el("mark", null, "[VENDOR TO CONFIRM: no approved SCS text and no RFP requirement maps to this subsection. SCS to provide the content for this subsection.]"));
    s.badge.className = "badge ready";
    s.badge.textContent = k && g ? "Approved + generated" : k ? "Approved text" : g ? "Generated" : "No content";
  }
}

async function refreshSub(id) {
  try {
    const o = await loadOutline();
    for (const sec of o.sections) for (const sub of sec.subsections) if (sub.id === id && S[id]) {
      S[id].kb = sub.kb; S[id].held = sub.held || []; S[id].unused = sub.unused || 0;
      S[id].paras = sub.paragraphs; S[id].state = "done";
    }
    paint(id);
  } catch (e) { S[id].state = "done"; paint(id); }
}

function apply(e) {
  noteTime(e);
  const s = S[e.sub];
  if (e.type === "subsection_start" && s) {
    s.state = "writing"; s.paras = []; s.shown = new Set(); s.hadLive = false; s.wait = null; paint(e.sub);
    if ($("#follow").checked) s.node.scrollIntoView({behavior: "smooth", block: "start"});
  } else if (e.type === "paragraphs" && s) {
    s.state = "writing"; s.paras = s.paras.concat(e.paragraphs);
    if (s.live) { s.pv.textContent = ""; s.live = false; if (pvSub === e.sub) pvSub = null; }   // swap preview for the final text in one paint
    s.wait = null;                                                                                 // next batch: the waiting words start again
    paint(e.sub);
  } else if ((e.type === "subsection_done" || e.type === "subsection_cached") && s) {
    s.state = "done"; paint(e.sub); refreshSub(e.sub);
  }
}

/* ------------------------------------------------------------ live text */
/* The text the model is writing right now, shown word by word under the finished paragraphs of the heading
   being written. The finished (checked) paragraphs replace it when the batch ends. */
let pvSub = null;
function setPreview(d) {
  const id = d && d.items && d.items.length ? d.sub : null;
  if (pvSub && pvSub !== id && S[pvSub]) { S[pvSub].pv.textContent = ""; S[pvSub].live = false; if (S[pvSub].state === "writing") paint(pvSub); }
  pvSub = id;
  if (!id || !S[id]) return;
  const s = S[id], wasLive = s.live;
  s.pv.textContent = "";
  d.items.forEach(it => s.pv.append(el("div", "p gen", it.text)));
  s.live = true; s.hadLive = true; s.wait = null;
  if (!wasLive) { s.state = "writing"; paint(id); }
  if ($("#follow").checked) s.pv.lastElementChild.scrollIntoView({block: "nearest"});
}
async function pvLoop() {
  if (job && running) {
    try { setPreview(await fetch("/jobs/" + job + "/preview").then(r => r.json())); } catch (e) {}
  } else if (pvSub) setPreview(null);
  setTimeout(pvLoop, 300);
}
pvLoop();

/* ------------------------------------------------------------ progress */
function chips(stages, run) {
  const box = $("#chips"); box.textContent = "";
  STAGES.forEach((st, i) => {
    let cls = "chip";
    const m = stages && stages[st] ? stages[st].status : "pending";
    if (run.state === "done" || m === "done") cls += " done";
    else if (run.state === "failed" && (run.error || "").startsWith(st)) cls += " failed";
    else if (run.state === "running" && run.stage === st) cls += " active";
    const chip = el("span", cls, (i + 1) + ". " + st);
    const secs = stageSecs(st, stages && stages[st], run);
    if (secs != null && !cls.includes("failed") && (cls.includes("done") || cls.includes("active"))) chip.append(el("span", "tm", "\u00b7 " + fmt(secs)));
    box.append(chip);
  });
}

async function poll() {
  if (!job) return;
  try {
    const [live, info] = await Promise.all([
      fetch("/jobs/" + job + "/live?since=" + next).then(r => r.json()),
      fetch("/jobs/" + job).then(r => r.json())
    ]);
    if (live.next < next) { next = 0; return poll(); }        // the event file was restarted by a new run: read it from the start
    next = live.next; live.events.forEach(apply);
    const run = live.run || {state: "idle"};
    running = run.state === "running";
    const assembled = !!(info.stages && info.stages.assemble && info.stages.assemble.status === "done");
    trackStages(run); lastInfo = info.stages; lastRun = run;
    chips(info.stages, run); renderTimes(); updateRedo();
    if (run.stage === "generate" && lastStage !== "generate") syncKb();
    lastStage = run.stage || lastStage;
    const left = order.filter(id => S[id].state !== "done").length;
    if (running) $("#stext").textContent = (STAGE_TEXT[run.stage] || "Working") + (run.stage === "generate" ? "  -  " + (order.length - left) + " of " + order.length + " headings ready" : "...");
    else if (run.state === "failed") $("#stext").textContent = "Stopped";
    else if (run.state === "done" || assembled) $("#stext").textContent = "Finished: the draft is ready";
    else $("#stext").textContent = "Not running. Press Continue to resume from the first unfinished step";
    showError(run.state === "failed" ? (run.error || "Failed") + "  (finished steps are kept; Retry continues from here)" : "");
    $("#cont").style.display = (!running && !assembled && run.state !== "failed") ? "" : "none";
    if (run.state === "done" || (assembled && !running)) showDownloads();
    clearTimeout(timer);
    if (running) timer = setTimeout(poll, 1500);
    else if (run.state === "done") finalSync();
  } catch (e) {
    $("#stext").textContent = "Cannot reach the server, retrying...";
    timer = setTimeout(poll, 3000);
  }
}

/* The approved text depends on what the RFP mentions, which is only known once it has been read.
   Re-read the selection when generation starts, so the page shows what the Word file will contain. */
async function syncKb() {
  try {
    const o = await loadOutline();
    o.sections.forEach(sec => sec.subsections.forEach(sub => {
      const s = S[sub.id]; if (!s) return;
      s.kb = sub.kb; s.held = sub.held || []; s.unused = sub.unused || 0;
      if (s.state !== "pending") paint(sub.id);
    }));
  } catch (e) {}
}

async function finalSync() {
  try { const o = await loadOutline(); buildDoc(o); } catch (e) {}
}

function showDownloads() {
  const d = $("#done"); if (d.childElementCount) return;
  d.style.display = "flex";
  const base = "/jobs/" + job + "/download/";
  const a = el("a", "btn main", "Download proposal (.docx)"); a.href = base + "proposal_draft.docx"; d.append(a);
  [["Things SCS must confirm (.csv)", "vendor_confirm.csv"], ["Validation report (.md)", "validation_report.md"],
   ["Coverage ledger (.csv)", "ledger.csv"], ["Requirements (.csv)", "requirements.csv"]].forEach(([t, f]) => {
    const x = el("a", "btn", t); x.href = base + f; d.append(x);
  });
}

/* ------------------------------------------------------------ run ONE step / ONE heading again */
const REDO_LABEL = {ingest: "Read the RFP", chunk: "Split into sections", index: "Build the search index",
                    requirements: "Extract requirements", generate: "Write the proposal", assemble: "Build the Word file"};
const REDO_WARN = {
  requirements: "The requirements are extracted again with the model (the slowest step). The proposal is not rewritten: run \"Write the proposal\" afterwards (tick Re-plan placements) to use the new requirements.",
  generate: "Every heading is written again with the model. Approved SCS text is not changed.",
  assemble: "The Word file is built again from the headings already written. The model is not used.",
  ingest: "The RFP is read again. Later steps are not run: redo them afterwards.",
  chunk: "The RFP is split again. Later steps are not run: redo them afterwards.",
  index: "The search index is built again. Later steps are not run: redo them afterwards."
};
(function () {
  const sel = $("#redostage");
  STAGES.forEach(st => { const o = el("option", null, REDO_LABEL[st]); o.value = st; sel.append(o); });
  sel.value = "generate";
  const sync = () => { $("#replanl").style.display = sel.value === "generate" ? "flex" : "none"; };
  sel.addEventListener("change", sync); sync();
  $("#redobtn").addEventListener("click", () => {
    const st = sel.value;
    const opts = st === "generate" ? {redo: true, force: true, replan: $("#replan").checked} : {force: true};
    runStep(st, opts, "Run only this step again: " + REDO_LABEL[st] + "?\n\n" + REDO_WARN[st] + "\n\nThe other steps are not run.");
  });
})();
function updateRedo() {
  $("#redobox").style.display = job ? "flex" : "none";
  $("#redobtn").disabled = running; $("#redostage").disabled = running;
  order.forEach(id => { const s = S[id]; if (s && s.rd) s.rd.style.display = (s.state === "done" && !running) ? "inline-block" : "none"; });
}
async function runStep(stage, opts, message) {
  if (!job) return;
  if (running) { showError("A run is in progress. Wait for it to finish, then try again."); return; }
  if (!confirm(message)) return;
  showError("");
  try {
    const r = await fetch("/jobs/" + job + "/run/" + stage, {method: "POST", headers: {"Content-Type": "application/json"}, body: JSON.stringify(opts)});
    if (!r.ok) { showError((await r.json()).detail || "Could not start"); return; }
  } catch (e) { showError("Cannot reach the server"); return; }
  running = true; updateRedo();
  $("#done").textContent = ""; $("#done").style.display = "none";
  poll();
}
function redoHeading(id) {
  const s = S[id]; if (!s) return;
  runStep("generate", {section: [id], redo: true, force: true},
          "Write heading " + id + " " + s.title + " again?\n\nOnly this heading is rewritten with the model. Other headings and approved SCS text are not changed.");
}

/* attach */
async function attach(id) {
  job = id; next = 0;
  history.replaceState(null, "", "?job=" + encodeURIComponent(id));
  $("#upload").style.display = "none"; $("#progress").style.display = "block"; $("#newbtn").style.display = "";
  $("#done").textContent = ""; $("#done").style.display = "none";
  buildDoc(await loadOutline());
  const live = await fetch("/jobs/" + job + "/live?since=0").then(r => r.json());
  if (live.run && live.run.state === "running") {          // page opened mid-run: replay this run's events
    let from = 0; live.events.forEach((e, i) => { if (e.type === "run_start") from = i; });
    live.events.slice(from).forEach(apply);
  }
  else learnTimes(live.events);                            // finished job: show how long each heading took
  next = live.next;
  order.forEach(paint);
  poll();
}

/* Which model is live: asks the server (GET /llm), which checks the model server only (no chat call). */
function showModel(d) {
  const box = $("#model");
  if (!d || !d.model) { box.style.display = "none"; return; }       // server without the /llm route: hide the badge
  box.style.display = "flex"; box.classList.toggle("off", !d.online);
  const t = box.querySelector(".mt"); t.textContent = "";
  t.append(el("b", null, d.model), el("span", "ms", "  \u00b7  " + (d.backend || "") + "  \u00b7  " + (d.online ? "live" : "offline")));
  box.title = d.online ? "Model server answers: " + (d.served || []).join(", ")
                       : "Model not reachable" + (d.error ? ": " + d.error : "") + ". Check BASE_URL and the Modal app.";
}
async function modelLoop() {
  try { const r = await fetch("/llm"); showModel(r.ok ? await r.json() : null); } catch (e) { showModel(null); }
  setTimeout(modelLoop, 20000);
}
modelLoop();

(function () {
  const hd = document.querySelector(".brand");
  const set = () => document.documentElement.style.setProperty("--hh", hd.offsetHeight + "px");
  set(); if (window.ResizeObserver) new ResizeObserver(set).observe(hd); window.addEventListener("resize", set);
})();

const q = new URLSearchParams(location.search).get("job");
/* Arriving from Stage 1: start the pipeline by itself when the job is new or unfinished and nothing is running. */
async function autoStart() {
  try {
    const [live, info] = await Promise.all([
      fetch("/jobs/" + job + "/live?since=0").then(r => r.json()),
      fetch("/jobs/" + job).then(r => r.json())
    ]);
    const state = (live.run || {}).state || "idle";
    const assembled = !!(info.stages && info.stages.assemble && info.stages.assemble.status === "done");
    if (state === "idle" && !assembled) await startPipeline();
  } catch (e) {}
}
if (q) attach(q).then(autoStart).catch(e => { showError(e.message); $("#upload").style.display = "block"; });
/* ---- sidebar headings (added; reads the page, does not change how it works) ---- */
(function () {
  const list = document.getElementById("sidelist"), toggle = document.getElementById("sidetoggle");
  let items = [], raf = 0;

  function stateOf(sub) {
    const b = sub.querySelector(".badge");
    if (!b) return "pending";
    if (b.classList.contains("ready")) return "done";
    if (b.classList.contains("writing")) return "writing";
    return "pending";
  }
  function go(target) {
    if (!target || !target.isConnected) return;
    if (typeof pauseFollow === "function") pauseFollow();      // so "Follow progress" does not pull you away
    target.scrollIntoView({behavior: "smooth", block: "start"});
    document.body.classList.remove("side-open");
  }
  function build(entries) {
    list.textContent = ""; items = [];
    let curSec = null;
    entries.forEach(en => {
      const b = document.createElement("button"); b.type = "button";
      b.className = "si " + en.kind;
      const bx = document.createElement("span"); bx.className = "bx";
      const nm = document.createElement("span"); nm.className = "nm";
      if (en.kind === "sub") { const n = document.createElement("span"); n.className = "n"; n.textContent = en.num; nm.append(n, document.createTextNode(en.title)); }
      else nm.textContent = en.title;
      if (en.kind === "sub" || en.hasBox) b.append(bx);
      b.append(nm);
      b.addEventListener("click", () => go(en.el));
      list.append(b);
      const it = {en, btn: b, kids: []};
      if (en.kind === "sec") curSec = it; else if (curSec) curSec.kids.push(it);
      items.push(it);
    });
  }
  function sync() {
    raf = 0;
    const doc = document.getElementById("doc");
    const entries = [];
    let lastSec = null;
    doc.querySelectorAll("h2.sec, .sub").forEach(n => {
      if (n.matches("h2.sec")) { lastSec = {kind: "sec", el: n, title: n.textContent, hasBox: false}; entries.push(lastSec); }
      else {
        const h = n.querySelector("h3"), num = n.querySelector(".num");
        const title = h ? Array.from(h.childNodes).filter(c => c.nodeType === 3).map(c => c.textContent).join("") : "";
        if (lastSec) lastSec.hasBox = true;
        entries.push({kind: "sub", el: n, num: num ? num.textContent : "", title});
      }
    });
    document.body.classList.toggle("side-on", entries.length > 0);
    const same = entries.length === items.length && entries.every((e, i) => items[i].en.el === e.el && items[i].en.title === e.title && items[i].en.hasBox === e.hasBox);
    if (!same) build(entries);
    items.forEach(it => {
      let st;
      if (it.en.kind === "sub") st = stateOf(it.en.el);
      else if (!it.kids.length) st = "";
      else st = it.kids.every(k => stateOf(k.en.el) === "done") ? "done" : it.kids.some(k => stateOf(k.en.el) !== "pending") ? "writing" : "pending";
      const cls = "si " + it.en.kind + (st ? " " + st : "");
      if (it.btn.className !== cls) it.btn.className = cls;
    });
  }
  const queue = () => { if (!raf) raf = requestAnimationFrame(sync); };
  new MutationObserver(queue).observe(document.getElementById("doc"), {childList: true, subtree: true, attributes: true, attributeFilter: ["class"]});
  toggle.addEventListener("click", () => document.body.classList.toggle("side-open"));
  sync();
})();