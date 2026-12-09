/* ColorLab frontend: batch RGB submission, job control, station metrics. */
"use strict";

const $ = (sel) => document.querySelector(sel);
const PSS_LIMIT_FALLBACK = 112;
// Batches at or below this size auto-render the full inline table (keeps the
// small-batch review flow and the DOM smoke test intact).  Larger batches
// (e.g. the cycled 200,000-color batch_00) never pull/render the whole
// result set: the card offers row-number lookup and a streaming CSV download.
const AUTO_FULL_RENDER_MAX = 8192;
const FULL_TABLE_LIMIT = 20000;

const state = {
  config: null,
  lastPid: { A: null, B: null },
  watchers: new Map(), // key -> { key, jid, label, el, rows, rowsLoaded, total }
};

// --------------------------------------------------------------------------
// Utilities
// --------------------------------------------------------------------------

function nowTs() {
  const d = new Date();
  const p = (n) => String(n).padStart(2, "0");
  return `${p(d.getHours())}:${p(d.getMinutes())}:${p(d.getSeconds())}`;
}

function log(msg, level = "info") {
  const box = $("#log");
  const line = document.createElement("div");
  line.className = `log-line ${level}`;
  const t = document.createElement("span");
  t.className = "t";
  t.textContent = nowTs();
  line.appendChild(t);
  line.appendChild(document.createTextNode(msg));
  box.prepend(line);
  while (box.children.length > 200) box.lastChild.remove();
}

let toastTimer = null;
function toast(msg, kind = "") {
  const el = $("#toast");
  el.textContent = msg;
  el.className = `toast ${kind}`;
  clearTimeout(toastTimer);
  toastTimer = setTimeout(() => el.classList.add("hidden"), 3600);
}

async function api(path, options = {}) {
  const opts = { method: options.method || "GET", headers: {} };
  if (options.body !== undefined) {
    opts.headers["Content-Type"] = "application/json";
    opts.body = JSON.stringify(options.body);
  }
  const resp = await fetch(path, opts);
  let data = null;
  try { data = await resp.json(); } catch (_) { data = { ok: false, error: `HTTP ${resp.status}` }; }
  data._http = resp.status;
  return data;
}

function fmtMiB(kb) {
  if (kb === null || kb === undefined) return "–";
  return (kb / 1024).toFixed(1);
}

// --------------------------------------------------------------------------
// RGB text parsing
// --------------------------------------------------------------------------

function parseRGBText(text) {
  const colors = [];
  const invalid = [];
  const re = /#([0-9a-fA-F]{6}|[0-9a-fA-F]{3})\b|rgb\(\s*(\d{1,3})\s*[,，]\s*(\d{1,3})\s*[,，]\s*(\d{1,3})\s*\)|(\d{1,3})\s*[,，]\s*(\d{1,3})\s*[,，]\s*(\d{1,3})|(?<![0-9a-fA-F])([0-9a-fA-F]{6})(?![0-9a-fA-F])/g;
  let m;
  while ((m = re.exec(text)) !== null) {
    let rgb = null;
    if (m[1]) {
      let h = m[1];
      if (h.length === 3) h = h.split("").map((c) => c + c).join("");
      rgb = [parseInt(h.slice(0, 2), 16), parseInt(h.slice(2, 4), 16), parseInt(h.slice(4, 6), 16)];
    } else if (m[2] !== undefined) {
      rgb = [+m[2], +m[3], +m[4]];
    } else if (m[5] !== undefined) {
      rgb = [+m[5], +m[6], +m[7]];
    } else if (m[8] !== undefined) {
      const h = m[8];
      rgb = [parseInt(h.slice(0, 2), 16), parseInt(h.slice(2, 4), 16), parseInt(h.slice(4, 6), 16)];
    }
    if (rgb && rgb.every((v) => Number.isInteger(v) && v >= 0 && v <= 255)) {
      colors.push(rgb);
    } else if (rgb) {
      invalid.push(rgb);
    }
  }
  return { colors, invalid };
}

// --------------------------------------------------------------------------
// Config / samples
// --------------------------------------------------------------------------

async function loadConfig() {
  const cfg = await api("/api/config");
  state.config = cfg;
  const sel = $("#sampleSelect");
  for (const s of cfg.samples || []) {
    const opt = document.createElement("option");
    opt.value = s.id;
    opt.textContent = `${s.batch_id || s.id} — ${s.count ?? "?"} 色${s.pause_at ? "（挂起原批 50%）" : ""}`;
    sel.appendChild(opt);
  }
  log(`已连接 Flask 查色页；发现 ${(cfg.samples || []).length} 个样例文件，PSS 阈值 ${cfg.pss_limit_mib} MiB`, "ok");
}

async function loadSelectedSample() {
  const id = $("#sampleSelect").value;
  if (!id) { toast("请先选择一个样例批次", "err"); return; }
  const data = await api(`/api/samples/${encodeURIComponent(id)}`);
  if (!data || !data.colors) { toast("样例加载失败", "err"); return; }
  $("#rgbInput").value = data.colors.map((c) => c.join(",")).join("\n");
  $("#parsedCount").textContent = `已载入 ${data.colors.length} 色（${data.batch_id || id}）`;
  const isSusp = !!data.pause_at;
  $("#autoPause").checked = isSusp;
  log(`载入样例 ${data.batch_id || id}：${data.colors.length} 色${isSusp ? "，已勾选 50% 自动暂停" : ""}`, "info");
  toast(`已载入 ${data.colors.length} 色`);
}

// --------------------------------------------------------------------------
// Stations rendering + mode switch
// --------------------------------------------------------------------------

function stationCardHTML(key, s) {
  const ok = !!s.ok;
  const mode = s.mode || "unknown";
  const pss = s.pss_kb;
  const stats = s.stats || {};
  const reader = s.reader || {};
  const pid = s.pid ?? "–";
  const pidChanged = state.lastPid[key] !== null && state.lastPid[key] !== pid;
  if (ok && state.lastPid[key] === null) state.lastPid[key] = pid;
  if (ok && pidChanged) {
    log(`⚠ 工位 ${key} PID 发生变化：${state.lastPid[key]} → ${pid}（预期应保持不变）`, "err");
    state.lastPid[key] = pid;
  }
  const readMs = stats.read_ms ?? 0;
  return `
    <div class="st-head">
      <div class="st-name"><span class="dot ${ok ? "ok" : "bad"}"></span>工位 ${key}${s.station ? "" : ""}
        <span class="hint">${key === "A" ? "印前工位 1" : "印前工位 2"}</span>
      </div>
      <span class="badge ${mode}">${mode === "full" ? "原读法 · 整表驻留" : mode === "paged" ? "省内存 · 4KiB 分页" : mode}</span>
    </div>
    <div class="st-metrics">
      <div class="metric"><div class="v">${fmtMiB(pss)}</div><div class="k">PSS (MiB)</div></div>
      <div class="metric"><div class="v">${stats.read_calls ?? "–"}</div><div class="k">读表调用数（累计）</div></div>
      <div class="metric"><div class="v">${readMs >= 1000 ? (readMs / 1000).toFixed(2) + " s" : readMs.toFixed(1) + " ms"}</div><div class="k">读表耗时（累计）</div></div>
    </div>
    <div class="pid-line">PID <span class="${pidChanged ? "pid-changed" : ""}">${pid}</span>
      · 已读表 ${stats.read_mib ?? 0} MiB
      · ${reader.distinct_pages_touched !== undefined ? `触及页 ${reader.distinct_pages_touched}/16384` : (reader.load_read_calls !== undefined ? `整表加载 ${reader.load_read_calls} 次读调用 / ${reader.load_wall_s ?? "?"}s` : "")}
      · 运行 ${s.uptime_s ?? "–"}s
    </div>
    <div class="st-foot" style="margin-top:10px">
      <span class="hint">${s.mode_label || ""}</span>
      <span>
        <button class="btn btn-mini btn-primary" data-stmode="paged" data-key="${key}" ${mode === "paged" ? "disabled" : ""}>切到省内存</button>
        <button class="btn btn-mini btn-warn" data-stmode="full" data-key="${key}" ${mode === "full" ? "disabled" : ""}>切回原读法</button>
      </span>
    </div>`;
}

async function refreshStations() {
  let data;
  try { data = await api("/api/stations"); } catch (_) { return; }
  const grid = $("#stationGrid");
  for (const key of ["A", "B"]) {
    const s = (data.stations && data.stations[key]) || { ok: false };
    const card = grid.querySelector(`.station-card[data-key="${key}"]`);
    if (card) card.innerHTML = stationCardHTML(key, s);
  }
  const sum = data.aggregated_pss_mib;
  const limit = state.config?.pss_limit_mib ?? PSS_LIMIT_FALLBACK;
  const gate = $("#pssGate");
  if (sum !== null && sum !== undefined) {
    $("#pssSum").textContent = sum.toFixed(1);
    const pct = Math.min(100, (sum / limit) * 100);
    const fill = $("#pssBarFill");
    fill.style.width = pct + "%";
    const over = sum > limit;
    fill.classList.toggle("over", over);
    const st = $("#pssState");
    st.className = "pss-state " + (over ? "over" : "ok");
    st.textContent = over ? `已超过 ${limit} MiB 阈值！` : `低于 ${limit} MiB 阈值（余量 ${(limit - sum).toFixed(1)} MiB）`;
  } else {
    $("#pssState").textContent = "工位 PSS 暂不可用";
  }
}

async function switchMode(targets, mode) {
  const labels = { full: "原读法（整表）", paged: "省内存分页读法" };
  log(`请求：${targets.join("+")} 切换到${labels[mode]} …`, "warn");
  for (const k of targets) {
    const card = document.querySelector(`.station-card[data-key="${k}"]`);
    card?.classList.add("switching");
  }
  const t0 = performance.now();
  const data = await api("/api/mode", { method: "POST", body: { mode, targets } });
  const ms = (performance.now() - t0).toFixed(0);
  for (const k of targets) document.querySelector(`.station-card[data-key="${k}"]`)?.classList.remove("switching");
  if (data.ok) {
    log(`切换完成（${ms} ms）：${targets.join("+")} → ${labels[mode]}；PID 保持不变`, "ok");
    toast(`已切换到${labels[mode]}`);
  } else {
    log(`切换失败：${JSON.stringify(data)}`, "err");
    toast("切换失败，见活动记录", "err");
  }
  await refreshStations();
}

// --------------------------------------------------------------------------
// Batch submission + job cards
// --------------------------------------------------------------------------

function addJobCard(key, jid, label, total) {
  const list = $("#jobList");
  const empty = list.querySelector(".empty");
  if (empty) empty.remove();
  const el = document.createElement("div");
  el.className = "job-card";
  el.dataset.key = key;
  el.dataset.jid = jid;
  el.innerHTML = `
    <div class="job-top">
      <div class="job-title">${escapeHtml(label)}</div>
      <div class="job-tags">
        <span class="tag ${key}">工位 ${key}</span>
        <span class="tag">${jid}</span>
        <span class="status-pill status-queued">排队</span>
      </div>
    </div>
    <div class="progress"><div style="width:0%"></div></div>
    <div class="job-meta">
      <span class="jm-total">0 / ${total}</span>
      <span class="jm-calls">读表调用 –</span>
      <span class="jm-time">读表耗时 –</span>
      <span class="jm-wall">总耗时 –</span>
    </div>
    <div class="job-actions">
      <button class="btn btn-mini" data-act="pause" data-key="${key}" data-jid="${jid}">暂停</button>
      <button class="btn btn-mini" data-act="resume" data-key="${key}" data-jid="${jid}" disabled>继续放行</button>
      <button class="btn btn-mini" data-act="results" data-key="${key}" data-jid="${jid}" disabled>查看逐色结果</button>
      <button class="btn btn-mini btn-primary" data-act="csv" data-key="${key}" data-jid="${jid}" disabled>下载整批 CSV</button>
      <button class="btn btn-mini" data-act="delete" data-key="${key}" data-jid="${jid}">移除</button>
    </div>
    <div class="row-check">
      <span class="rc-label">按行号核对</span>
      <input type="number" class="rc-input" data-role="row-no" min="1" max="${total}" step="1"
             placeholder="行号 1–${total}" inputmode="numeric" aria-label="按行号核对（1 起）">
      <button class="btn btn-mini btn-primary" data-act="row" data-key="${key}" data-jid="${jid}" disabled>核对该行</button>
      <span class="rc-result" data-role="row-result" aria-live="polite"></span>
    </div>
    <div class="result-slot"></div>`;
  list.prepend(el);
  const w = { key, jid, label, el, rows: null, rowsLoaded: false, total: total || 0 };
  state.watchers.set(`${key}:${jid}`, w);
  updateJobCount();
  return w;
}

function escapeHtml(s) {
  return String(s).replace(/[&<>"']/g, (c) =>
    ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));
}

function updateJobCount() {
  $("#jobCount").textContent = `跟踪中 ${state.watchers.size} 个任务`;
}

function renderJobSnapshot(w, s) {
  const el = w.el;
  el.className = `job-card ${s.status}`;
  if (Number.isInteger(s.total) && s.total > 0) w.total = s.total;
  const pill = el.querySelector(".status-pill");
  const statusText = { queued: "排队", running: "查色中", paused: "已暂停（挂起）", done: "已完成", error: "失败" }[s.status] || s.status;
  pill.className = `status-pill status-${s.status}`;
  pill.textContent = statusText + (s.auto_paused && s.status === "paused" ? " @50%" : "");
  el.querySelector(".progress > div").style.width = `${(s.progress || 0) * 100}%`;
  el.querySelector(".jm-total").textContent = `${s.processed} / ${s.total}`;
  el.querySelector(".jm-calls").textContent = `读表调用 ${s.read_calls}`;
  el.querySelector(".jm-time").textContent = `读表耗时 ${s.read_ms} ms`;
  el.querySelector(".jm-wall").textContent = `总耗时 ${s.duration_s ?? "–"} s`;
  el.querySelector('[data-act="pause"]').disabled = !(s.status === "running" || s.status === "queued");
  el.querySelector('[data-act="resume"]').disabled = s.status !== "paused";
  const done = s.status === "done";
  el.querySelector('[data-act="results"]').disabled = !done;
  el.querySelector('[data-act="csv"]').disabled = !done;
  const rowBtn = el.querySelector('[data-act="row"]');
  if (rowBtn) rowBtn.disabled = !done;
  const rowInput = el.querySelector('[data-role="row-no"]');
  if (rowInput && w.total) {
    rowInput.max = String(w.total);
    rowInput.placeholder = `行号 1–${w.total}`;
  }
  if (s.status === "error" && !el.querySelector(".job-error-text")) {
    const d = document.createElement("div");
    d.className = "job-error-text";
    d.textContent = s.error || "unknown error";
    el.querySelector(".result-slot").appendChild(d);
  }
}

async function fetchAndRenderResults(w) {
  if (w.rowsLoaded || w.loadingRows) return;
  w.loadingRows = true;
  let data;
  try {
    data = await api(`/api/jobs/${w.key}/${encodeURIComponent(w.jid)}/results`);
  } finally {
    w.loadingRows = false;
  }
  if (!data || !data.rows) { toast("结果获取失败", "err"); return; }
  w.rows = data.rows;
  w.rowsLoaded = true;
  const slot = w.el.querySelector(".result-slot");
  slot.innerHTML = `
    <div class="result-wrap">
      <table class="results">
        <thead><tr><th>#</th><th>R</th><th>G</th><th>B</th><th>色样</th><th>C</th><th>M</th><th>Y</th><th>K</th></tr></thead>
        <tbody></tbody>
      </table>
    </div>`;
  const tb = slot.querySelector("tbody");
  const frag = document.createDocumentFragment();
  data.rows.forEach((row, i) => {
    const [r, g, b, c, m, y, k] = row;
    const tr = document.createElement("tr");
    tr.innerHTML = `<td>${i + 1}</td><td class="rgb">${r}</td><td class="rgb">${g}</td><td class="rgb">${b}</td>
      <td><span class="swatch" style="background:rgb(${r},${g},${b})"></span></td>
      <td class="cmyk">${c}</td><td class="cmyk">${m}</td><td class="cmyk">${y}</td><td class="cmyk">${k}</td>`;
    frag.appendChild(tr);
  });
  tb.appendChild(frag);
  log(`任务 ${w.jid}（工位 ${w.key}）结果已渲染：${data.rows.length} 色`, "ok");
}

function csvUrl(w) {
  return `/api/jobs/${w.key}/${encodeURIComponent(w.jid)}/csv`;
}

function downloadJobCSV(w) {
  // The server streams the exact original CSV dialect
  // (header r,g,b,c,m,y,k; rows in job order; no whole-batch buffering on
  // the web/station side).  A same-origin anchor lets the browser save the
  // stream directly; a slow/aborted transfer never touches the result store.
  const a = document.createElement("a");
  a.href = csvUrl(w);
  a.rel = "noopener";
  a.download = `colorlab-${w.key}-${w.jid}.csv`;
  document.body.appendChild(a);
  a.click();
  a.remove();
  log(`开始下载整批 CSV：任务 ${w.jid}（工位 ${w.key}，共 ${w.total} 行，流式输出）`, "ok");
}

function renderRowResult(w, data) {
  const slot = w.el.querySelector('[data-role="row-result"]');
  if (!slot) return;
  const [r, g, b, c, m, y, k] = data.values || [];
  slot.innerHTML = "";
  const box = document.createElement("span");
  box.className = "rc-found";
  const sw = document.createElement("span");
  sw.className = "swatch";
  sw.style.background = `rgb(${r},${g},${b})`;
  box.appendChild(sw);
  box.appendChild(document.createTextNode(`第 ${data.row_no} 行核对：RGB `));
  const rgbCode = document.createElement("code");
  rgbCode.textContent = `${r},${g},${b}`;
  box.appendChild(rgbCode);
  box.appendChild(document.createTextNode(" → CMYK "));
  const cmykCode = document.createElement("code");
  cmykCode.textContent = `${c},${m},${y},${k}`;
  box.appendChild(cmykCode);
  slot.appendChild(box);
}

async function checkRow(w) {
  const input = w.el.querySelector('[data-role="row-no"]');
  const slot = w.el.querySelector('[data-role="row-result"]');
  const raw = (input?.value || "").trim();
  const n = Number(raw);
  if (!raw || !Number.isInteger(n) || n < 1 || (w.total && n > w.total)) {
    if (slot) slot.innerHTML = `<span class="rc-err">请输入 1–${w.total || "?"} 之间的行号</span>`;
    toast(`行号须为 1–${w.total} 的整数`, "err");
    return;
  }
  if (slot) slot.innerHTML = `<span class="rc-pending">正在取第 ${n} 行…</span>`;
  const data = await api(`/api/jobs/${w.key}/${encodeURIComponent(w.jid)}/row?n=${encodeURIComponent(n)}`);
  if (!data || data._http >= 400 || !Array.isArray(data.values)) {
    if (slot) slot.innerHTML = `<span class="rc-err">该行查询失败：${escapeHtml(data?.error || `HTTP ${data?._http}`)}</span>`;
    log(`行号核对失败 ${w.key}/${w.jid}#${n}：${data?.error || data?._http}`, "err");
    return;
  }
  renderRowResult(w, data);
  const [r, g, b, c, m, y, k] = data.values;
  log(`任务 ${w.jid}（工位 ${w.key}）第 ${n}/${w.total} 行：RGB(${r},${g},${b}) → CMYK(${c},${m},${y},${k})`, "ok");
}

async function pollJobs() {
  for (const w of state.watchers.values()) {
    try {
      const s = await api(`/api/jobs/${w.key}/${encodeURIComponent(w.jid)}`);
      if (!s || s._http >= 400) continue;
      renderJobSnapshot(w, s);
      if (s.status === "done" && !w.rowsLoaded && (s.total || 0) <= AUTO_FULL_RENDER_MAX) {
        // Small batches: keep the historical auto-load + inline table.
        // Large batches are served via row lookup + streaming CSV instead.
        await fetchAndRenderResults(w);
      } else if (s.status === "done" && !w.largeReadyLogged && (s.total || 0) > AUTO_FULL_RENDER_MAX) {
        w.largeReadyLogged = true;
        log(`大批次 ${w.jid}（工位 ${w.key}，${s.total} 行）已算完：可用行号核对或下载整批 CSV（流式，不整批取结果）`, "ok");
      }
    } catch (_) { /* transient */ }
  }
}

async function submitBatch() {
  const text = $("#rgbInput").value;
  const { colors, invalid } = parseRGBText(text);
  if (!colors.length) { toast("未解析到合法 RGB 颜色", "err"); log("提交失败：文本中没有合法 RGB", "err"); return; }
  if (invalid.length) log(`忽略 ${invalid.length} 个越界/无法解析的颜色`, "warn");
  const targets = [];
  if ($("#targetA").checked) targets.push("A");
  if ($("#targetB").checked) targets.push("B");
  if (!targets.length) { toast("至少选择一个工位", "err"); return; }
  const autoPause = $("#autoPause").checked;
  const label = `网页批次 ${nowTs()}${autoPause ? "（50% 自动暂停）" : ""}`;
  $("#parsedCount").textContent = `已解析 ${colors.length} 色`;
  const btn = $("#btnSubmit");
  btn.disabled = true;
  try {
    const data = await api("/api/batches", {
      method: "POST",
      body: { targets, colors, pause_at: autoPause ? 0.5 : null, name: label, batch_id: label },
    });
    if (!data.ok) {
      log(`提交失败：${JSON.stringify(data).slice(0, 300)}`, "err");
      toast("提交失败，见活动记录", "err");
      return;
    }
    log(`提交批次「${label}」：${colors.length} 色 → 工位 ${targets.join("+")}${autoPause ? "；将在半途自动暂停" : ""}`, "ok");
    for (const k of targets) {
      const p = data.jobs?.[k]?.payload;
      if (p && p.ok) addJobCard(k, p.job_id, label, p.total || colors.length);
      else log(`工位 ${k} 未接受任务：${JSON.stringify(data.jobs?.[k])}`, "err");
    }
    toast(`已提交 ${colors.length} 色到 ${targets.join("+")}`);
  } finally {
    btn.disabled = false;
  }
}

// --------------------------------------------------------------------------
// Events
// --------------------------------------------------------------------------

$("#btnLoadSample").addEventListener("click", loadSelectedSample);
$("#btnParse").addEventListener("click", () => {
  const { colors, invalid } = parseRGBText($("#rgbInput").value);
  $("#parsedCount").textContent = `已解析 ${colors.length} 色${invalid.length ? `，忽略 ${invalid.length} 个非法值` : ""}`;
  log(`文本解析：${colors.length} 个合法 RGB${invalid.length ? `，${invalid.length} 个非法` : ""}`, colors.length ? "ok" : "err");
});
$("#btnSubmit").addEventListener("click", submitBatch);
$("#btnClearLog").addEventListener("click", () => { $("#log").innerHTML = ""; });
$("#btnAllPaged").addEventListener("click", () => switchMode(["A", "B"], "paged"));
$("#btnAllFull").addEventListener("click", () => switchMode(["A", "B"], "full"));

$("#stationGrid").addEventListener("click", (e) => {
  const btn = e.target.closest("button[data-stmode]");
  if (!btn || btn.disabled) return;
  switchMode([btn.dataset.key], btn.dataset.stmode);
});

$("#jobList").addEventListener("click", async (e) => {
  const btn = e.target.closest("button[data-act]");
  if (!btn || btn.disabled) return;
  const { act, key, jid } = btn.dataset;
  const w = state.watchers.get(`${key}:${jid}`);
  if (act === "pause") {
    await api(`/api/jobs/${key}/${encodeURIComponent(jid)}/pause`, { method: "POST" });
    log(`已请求暂停任务 ${jid}（工位 ${key}），将在当前色块边界挂起`, "warn");
  } else if (act === "resume") {
    await api(`/api/jobs/${key}/${encodeURIComponent(jid)}/resume`, { method: "POST" });
    log(`已放行任务 ${jid}（工位 ${key}），继续查色`, "ok");
  } else if (act === "row") {
    if (w) await checkRow(w);
  } else if (act === "results") {
    if (w) {
      const slot = w.el.querySelector(".result-slot");
      const wrap = slot.querySelector(".result-wrap");
      const hint = slot.querySelector(".large-hint");
      if (wrap) {
        wrap.remove();
      } else if (hint) {
        hint.remove();
      } else if ((w.total || 0) > FULL_TABLE_LIMIT) {
        const d = document.createElement("div");
        d.className = "large-hint";
        d.textContent = `本批共 ${w.total} 行，不整表渲染以保证页面与服务内存平稳；请用上方「按行号核对」查任意行，或点「下载整批 CSV」获取全部行（表头、行序、色值与原流程一致）。`;
        slot.appendChild(d);
      } else {
        await fetchAndRenderResults(w);
      }
    }
  } else if (act === "csv") {
    if (w) downloadJobCSV(w);
  } else if (act === "delete") {
    await api(`/api/jobs/${key}/${encodeURIComponent(jid)}`, { method: "DELETE" });
    if (w) w.el.remove();
    state.watchers.delete(`${key}:${jid}`);
    updateJobCount();
  }
});

// Pressing Enter in the row-number box checks that row.
$("#jobList").addEventListener("keydown", async (e) => {
  if (e.key !== "Enter" || !(e.target instanceof HTMLInputElement)
      || !e.target.matches('input[data-role="row-no"]')) return;
  const card = e.target.closest(".job-card");
  const w = state.watchers.get(`${card?.dataset.key}:${card?.dataset.jid}`);
  if (w) { e.preventDefault(); await checkRow(w); }
});

// Ctrl+Enter in textarea submits
$("#rgbInput").addEventListener("keydown", (e) => {
  if ((e.ctrlKey || e.metaKey) && e.key === "Enter") submitBatch();
});

// --------------------------------------------------------------------------
// Boot + polling
// --------------------------------------------------------------------------

(async function boot() {
  await loadConfig();
  await refreshStations();
  log("页面就绪。大批次完成后可在任务卡按行号核对任一色，或流式下载整批 CSV（不整批取结果、内存平稳）；旧流程（挂起→切省内存→20 批→放行→回退）仍可按原步骤操作", "info");
  setInterval(() => { refreshStations(); pollJobs(); }, 1000);
})();
