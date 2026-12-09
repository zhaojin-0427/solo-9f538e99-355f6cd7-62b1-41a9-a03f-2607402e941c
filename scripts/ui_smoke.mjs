// Real-DOM smoke test for the ColorLab Flask page (jsdom + the live stack).
// Drives the exact handlers in src/colorlab/webui/static/app.js against the
// running Flask app at http://127.0.0.1:8080 and checks rendered output.
//
// Run: node scripts/ui_smoke.mjs   (jsdom installed under .tooling/jsdom-ui)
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
// Route the page's relative fetch() calls to the live stack.
window.fetch = (p, opts) => globalThis.fetch(new URL(p, BASE).toString(), opts);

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
    await sleep(150);
  }
  throw new Error(`waitFor timeout: ${label} ${lastErr?.message || ''}`);
}

let rc = 0;
try {
  // 1. Boot: both station cards turn green with metrics.
  await waitFor(() => window.document.querySelectorAll('#stationGrid .station-card .dot.ok').length === 2,
    { label: 'two station dots ok' });
  await sleep(600);
  const cardText = (k) => window.document.querySelector(`.station-card[data-key="${k}"]`).textContent
    .replace(/\s+/g, ' ').trim();
  console.log('CARD A:', cardText('A').slice(0, 260));
  console.log('CARD B:', cardText('B').slice(0, 260));
  console.log('PSS gate sum:', window.document.getElementById('pssSum').textContent,
    '| state:', window.document.getElementById('pssState').textContent);
  if (window.document.getElementById('pssSum').textContent === '–') errors.push('PSS sum never rendered');

  // 2. Submit a tiny batch via the page button; verify rendered CMYK table.
  const ta = window.document.getElementById('rgbInput');
  ta.value = '255,0,0\n0,255,0\n0,0,255\n0,0,0\n255,255,255';
  window.document.getElementById('btnSubmit').click();
  const smallCard = await waitFor(() => {
    const c = window.document.querySelector('#jobList .job-card.done');
    return c && c.querySelectorAll('table.results tbody tr').length === 5 ? c : null;
  }, { label: 'small batch rendered 5 rows' });
  const rows = [...smallCard.querySelectorAll('table.results tbody tr')]
    .map((tr) => [...tr.querySelectorAll('td')].map((td) => td.textContent.trim()));
  console.log('SMALL UI ROWS:', JSON.stringify(rows));
  const expect = [
    ['0', '255', '255', '0'], // red
    ['255', '0', '255', '0'], // green
    ['255', '255', '0', '0'], // blue
    ['0', '0', '0', '255'],   // black
    ['0', '0', '0', '0'],     // white
  ];
  rows.forEach((r, i) => {
    const got = r.slice(5, 9);
    if (JSON.stringify(got) !== JSON.stringify(expect[i])) {
      errors.push(`UI row ${i} CMYK ${JSON.stringify(got)} != expected ${JSON.stringify(expect[i])}`);
    }
  });

  // 3. Per-station mode switch through the card button; PID must stay.
  const pidA = cardText('A').match(/PID\s*(\d+)/)[1];
  window.document.querySelector('button[data-stmode="paged"][data-key="A"]').click();
  await waitFor(() => window.document.querySelector('button[data-stmode="paged"][data-key="A"]').disabled === true,
    { label: 'A paged button becomes disabled' });
  await sleep(400);
  const cardA = window.document.querySelector('.station-card[data-key="A"]');
  const badgeA = cardA.querySelector('.badge').textContent;
  const pidA2 = cardA.textContent.match(/PID\s*(\d+)/)[1];
  console.log('UI SWITCH A->paged badge=', badgeA, 'pid', pidA, '->', pidA2);
  if (!badgeA.includes('省内存')) errors.push(`badge not paged: ${badgeA}`);
  if (pidA !== pidA2) errors.push(`PID changed via UI switch: ${pidA} -> ${pidA2}`);

  // Switch A back to original full via the page button (rollback at UI level).
  window.document.querySelector('button[data-stmode="full"][data-key="A"]').click();
  await waitFor(() => window.document.querySelector('button[data-stmode="full"][data-key="A"]').disabled === true,
    { label: 'A full button becomes disabled' });
  await sleep(400);
  const badgeA2 = window.document.querySelector('.station-card[data-key="A"] .badge').textContent;
  console.log('UI ROLLBACK A->full badge=', badgeA2);
  if (!badgeA2.includes('原读法')) errors.push(`badge not full after rollback: ${badgeA2}`);

  // 4. Load the attached 4096-color sample through the dropdown + button.
  const sel = window.document.getElementById('sampleSelect');
  console.log('sample dropdown options:', sel.options.length);
  if (sel.options.length < 22) errors.push(`sample options too few: ${sel.options.length}`);
  sel.value = 'batch_00';
  window.document.getElementById('btnLoadSample').click();
  await waitFor(() => window.document.getElementById('rgbInput').value.split('\n').length === 4096,
    { label: 'batch_00 loaded into textarea (4096 lines)' });
  console.log('LOADED:', window.document.getElementById('parsedCount').textContent);

  // 5. Submit with 50% auto-pause, then use the card's 继续放行 button.
  window.document.getElementById('autoPause').checked = true;
  window.document.getElementById('btnSubmit').click();
  const pausedCard = await waitFor(() => window.document.querySelector('#jobList .job-card.paused'),
    { timeout: 20000, label: '4096 batch reaches paused state in UI' });
  const pill = pausedCard.querySelector('.status-pill').textContent;
  const totalTxt = pausedCard.querySelector('.jm-total').textContent;
  console.log('UI PAUSED:', pill, '|', totalTxt);
  if (!pill.includes('暂停')) errors.push(`pause pill wrong: ${pill}`);
  if (!totalTxt.startsWith('2048 / 4096')) errors.push(`pause not at half: ${totalTxt}`);
  const resumeBtn = pausedCard.querySelector('button[data-act="resume"]');
  if (resumeBtn.disabled) errors.push('resume button disabled while paused');
  resumeBtn.click();
  await waitFor(() => pausedCard.classList.contains('done')
    && pausedCard.querySelectorAll('table.results tbody tr').length === 4096,
    { timeout: 40000, label: 'paused batch resumed and 4096 rows rendered' });
  console.log('UI RESUME DONE: rendered rows =', pausedCard.querySelectorAll('table.results tbody tr').length);

  await sleep(500);
  console.log('activity log lines:', window.document.querySelectorAll('#log .log-line').length);
  console.log('TOAST last:', window.document.getElementById('toast').textContent);
} catch (e) {
  errors.push(`SMOKE EXCEPTION: ${e.stack || e.message}`);
  console.error(e);
}

console.log('\n=== UI SMOKE', errors.length ? 'FAIL' : 'PASS', '===');
for (const e of errors) console.log('ERROR:', e);
rc = errors.length ? 1 : 0;
process.exit(rc);
