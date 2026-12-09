// DOM-level smoke for the large-batch result flow added by the fix:
//   * task card exposes a 1-based row-number checker that calls the new
//     /api/jobs/<key>/<jid>/row?n= endpoint and renders the single row;
//   * pressing Enter in the row box works;
//   * the CSV button triggers the streaming /api/jobs/<key>/<jid>/csv URL
//     (anchor download wiring) and the streamed CSV has the original header
//     and exact per-row values.
//
// Run: node scripts/ui_rowcheck_smoke.mjs   (jsdom under .tooling/jsdom-ui)
import { createRequire } from 'node:module';
import fs from 'node:fs';

const require = createRequire('/workspace/.tooling/jsdom-ui/package.json');
const { JSDOM, VirtualConsole } = require('jsdom');

const ROOT = '/workspace';
const BASE = 'http://127.0.0.1:8080';
const html = fs.readFileSync(`${ROOT}/src/colorlab/webui/templates/index.html`, 'utf8');
const appJs = fs.readFileSync(`${ROOT}/src/colorlab/webui/static/app.js`, 'utf8');

const errors = [];
const vc = new VirtualConsole();
vc.on('jsdomError', (e) => errors.push(`jsdomError: ${e.detail?.stack || e.message || e}`));

const dom = new JSDOM(html, {
  url: 'http://localhost:8080/',
  runScripts: 'outside-only',
  pretendToBeVisual: true,
  virtualConsole: vc,
});
const { window } = dom;
window.addEventListener('error', (e) => errors.push(`window.error: ${e.message}`));
window.fetch = (p, opts) => globalThis.fetch(new URL(p, BASE).toString(), opts);

// Capture anchor clicks (CSV download wiring) instead of letting jsdom attempt
// navigation, which is not implemented in jsdom.
let lastCsvHref = null;
window.HTMLAnchorElement.prototype.click = function clickSpy() {
  if (this.hasAttribute('download') && this.href.includes('/csv')) lastCsvHref = this.href;
};

window.eval(appJs);

const sleep = (ms) => new Promise((r) => setTimeout(r, ms));
async function waitFor(fn, { timeout = 25000, label = '' } = {}) {
  const t0 = Date.now();
  let lastErr = null;
  while (Date.now() - t0 < timeout) {
    try {
      const v = fn();
      if (v) return v;
    } catch (e) { lastErr = e; }
    await sleep(120);
  }
  throw new Error(`waitFor timeout: ${label} ${lastErr?.message || ''}`);
}

const COLORS = [
  [255, 0, 0], [0, 255, 0], [0, 0, 255], [0, 0, 0], [255, 255, 255],
  [255, 0, 255], [0, 255, 255], [12, 34, 56], [200, 100, 50], [99, 99, 99],
  [255, 128, 0], [1, 2, 3],
];
const EXPECT_CMYK = {
  1: [0, 255, 255, 0],    // red
  7: [255, 0, 0, 0],      // cyan
  12: [170, 85, 0, 252],   // (1,2,3)
};

let rc = 0;
try {
  await waitFor(() => window.document.querySelectorAll('#stationGrid .station-card .dot.ok').length === 2,
    { label: 'two station dots ok' });

  // Submit the 12 colors to station A only through the real page controls.
  const ta = window.document.getElementById('rgbInput');
  ta.value = COLORS.map((c) => c.join(',')).join('\n');
  window.document.getElementById('targetB').checked = false;
  window.document.getElementById('targetA').checked = true;
  window.document.getElementById('btnSubmit').click();

  const card = await waitFor(() => {
    const c = window.document.querySelector('#jobList .job-card.done[data-key="A"]');
    return c && c.querySelectorAll('table.results tbody tr').length === COLORS.length ? c : null;
  }, { label: '12-row card done and auto-rendered' });
  const jid = card.dataset.jid;
  console.log('CARD jid =', jid);

  // Row checker: type 7 and click 核对该行.
  const rowInput = card.querySelector('input[data-role="row-no"]');
  if (!rowInput) errors.push('row-number input missing from job card');
  rowInput.value = '7';
  card.querySelector('button[data-act="row"]').click();
  const found = await waitFor(() => card.querySelector('.rc-found'), { label: 'row 7 result rendered' });
  const text7 = found.textContent.replace(/\s+/g, ' ').trim();
  console.log('ROW7:', text7);
  if (!text7.includes('第 7 行')) errors.push(`row result missing line number: ${text7}`);
  const got7 = [...found.querySelectorAll('code')].map((c) => c.textContent);
  if (got7[1] !== EXPECT_CMYK[7].join(',')) errors.push(`row7 CMYK ${got7[1]} != ${EXPECT_CMYK[7]}`);

  // Enter key on the box checks row 1 (red).
  rowInput.value = '1';
  rowInput.dispatchEvent(new window.KeyboardEvent('keydown', { key: 'Enter', bubbles: true, cancelable: true }));
  await waitFor(() => {
    const f = card.querySelector('.rc-found');
    return f && f.textContent.includes('第 1 行');
  }, { label: 'Enter checks row 1' });
  const found1 = card.querySelector('.rc-found');
  const got1 = [...found1.querySelectorAll('code')].map((c) => c.textContent);
  console.log('ROW1:', found1.textContent.replace(/\s+/g, ' ').trim(), '| codes', got1);
  if (got1[1] !== EXPECT_CMYK[1].join(',')) errors.push(`row1 CMYK ${got1[1]} != ${EXPECT_CMYK[1]}`);

  // Invalid row number shows an inline error.
  rowInput.value = '999';
  card.querySelector('button[data-act="row"]').click();
  await waitFor(() => card.querySelector('.rc-err'), { label: 'invalid row error shown' });
  console.log('INVALID:', card.querySelector('.rc-err').textContent.trim());

  // CSV button wires the streaming URL; fetch it for real and verify dialect.
  lastCsvHref = null;
  card.querySelector('button[data-act="csv"]').click();
  await waitFor(() => lastCsvHref && lastCsvHref.includes(`/api/jobs/A/${jid}/csv`),
    { label: 'CSV anchor points at streaming endpoint' });
  console.log('CSV HREF:', lastCsvHref);
  const resp = await globalThis.fetch(lastCsvHref);
  if (resp.status !== 200) errors.push(`CSV fetch status ${resp.status}`);
  const csv = await resp.text();
  const lines = csv.split('\n');
  if (lines[0] !== 'r,g,b,c,m,y,k') errors.push(`CSV header wrong: ${lines[0]}`);
  if (lines.length !== COLORS.length + 1) errors.push(`CSV line count ${lines.length} != ${COLORS.length + 1}`);
  const line7 = lines[7];
  if (line7 !== `0,255,255,${EXPECT_CMYK[7].join(',')}`) errors.push(`CSV line7 wrong: ${line7}`);
  const line12 = lines[12];
  if (line12 !== `1,2,3,${EXPECT_CMYK[12].join(',')}`) errors.push(`CSV line12 wrong: ${line12}`);
  console.log('CSV first 3 lines:', lines.slice(0, 3).join(' | '), '... last:', lines.at(-1));

  // The row button must stay disabled while the job is not done (cards are
  // only created for accepted jobs; here just verify final state enabled).
  if (card.querySelector('button[data-act="row"]').disabled) errors.push('row button disabled on done card');
} catch (e) {
  errors.push(`SMOKE EXCEPTION: ${e.stack || e.message}`);
  console.error(e);
}

console.log('\n=== UI ROWCHECK SMOKE', errors.length ? 'FAIL' : 'PASS', '===');
for (const e of errors) console.log('ERROR:', e);
rc = errors.length ? 1 : 0;
process.exit(rc);
