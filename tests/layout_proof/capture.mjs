#!/usr/bin/env node
/* tanktok · headless capture driver for the layout proof.
 *
 * Reads a job file, drives headless Chrome over CDP with no dependencies
 * (node's built-in WebSocket), and writes one PNG per shot at the exact
 * requested viewport, with a transparent page background. Each shot also
 * records DOM metrics (the pane's own box, any element outside the viewport,
 * any text clipped by its own element), so the proof can say *where* ink
 * leaves the box, not only that the alpha count changed.
 *
 * Job file:
 *   { "chrome": "/usr/bin/google-chrome", "out": "/dir",
 *     "shots": [ { "name": "hud", "url": "http://...", "w": 634, "h": 40,
 *                  "settle": 2200, "freezePerf": false } ] }
 * Prints one JSON array of results to stdout.
 */
import { spawn } from 'node:child_process';
import { mkdtempSync, writeFileSync, readFileSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { join } from 'node:path';

const job = JSON.parse(readFileSync(process.argv[2], 'utf8'));
const OUT = job.out;
const sleep = (ms) => new Promise((r) => setTimeout(r, ms));

/* A frozen performance.now() pins the shell picker's countdown and rule width:
 * the picker reads its own clock from the frame, so a still of it must not
 * depend on how long the page has been open. Date.now() is deliberately left
 * alone; the notice line's hold is 8 s and every shot settles in under 3 s. */
const FREEZE_PERF = 'performance.now = () => 1000;';

async function waitForDevtools(port, deadline = 15000) {
  const end = Date.now() + deadline;
  while (Date.now() < end) {
    try {
      const r = await fetch(`http://127.0.0.1:${port}/json/version`);
      if (r.ok) return (await r.json()).webSocketDebuggerUrl;
    } catch {}
    await sleep(120);
  }
  throw new Error('devtools did not come up');
}

function cdp(url) {
  const ws = new WebSocket(url);
  let id = 0;
  const pending = new Map();
  const ready = new Promise((res, rej) => {
    ws.onopen = res;
    ws.onerror = () => rej(new Error('cdp socket error'));
  });
  ws.onmessage = (ev) => {
    const m = JSON.parse(ev.data);
    if (m.id && pending.has(m.id)) {
      const { res, rej } = pending.get(m.id);
      pending.delete(m.id);
      m.error ? rej(new Error(m.error.message)) : res(m.result);
    }
  };
  const send = (method, params = {}, sessionId) => new Promise((res, rej) => {
    const n = ++id;
    pending.set(n, { res, rej });
    ws.send(JSON.stringify({ id: n, method, params, ...(sessionId ? { sessionId } : {}) }));
  });
  return { ready, send, close: () => ws.close() };
}

const METRICS = `(() => {
  const vw = innerWidth, vh = innerHeight;
  const r2 = (el) => { const r = el.getBoundingClientRect();
    return { x: +r.x.toFixed(2), y: +r.y.toFixed(2), w: +r.width.toFixed(2), h: +r.height.toFixed(2) }; };
  const pane = document.querySelector('.pane') || document.getElementById('panel');
  const over = [], cut = [];
  /* Whether an ancestor clips this box. Body/html are skipped: every pane sets
     overflow:hidden there, and that is the page, not a truncating line. */
  const clippedBy = (el) => {
    for (let p = el.parentElement; p && p !== document.body; p = p.parentElement) {
      if (getComputedStyle(p).overflow !== 'visible') return true;
    }
    return false;
  };
  for (const el of document.querySelectorAll('body *')) {
    const r = el.getBoundingClientRect();
    if (!r.width || !r.height) continue;
    if (el.tagName === 'IFRAME') continue;
    const st = getComputedStyle(el);
    /* An inline box's rect is the union of its line boxes, never its painted
       extent: inside a truncating parent it still reports the whole unclipped
       run (the notice's <b> is 724px in a 610px box). Listing that as "outside
       the box" reads as a crop that is not there, so an inline box a clipping
       ancestor already cuts is reported by cut instead. */
    if (r.left < -0.5 || r.top < -0.5 || r.right > vw + 0.5 || r.bottom > vh + 0.5) {
      if (!(st.display === 'inline' && clippedBy(el))) {
        over.push({ tag: el.tagName.toLowerCase(), cls: String(el.className || '').slice(0, 40), r: r2(el) });
      }
    }
    /* Any box that hides its overflow and is wider inside than out is showing
       an ellipsis (or a hard cut): say which, so a cut sentence is a stated
       policy rather than an unexplained number in the report. */
    if (st.overflow !== 'visible' && el.clientWidth > 0
        && el.scrollWidth > el.clientWidth + 1) {
      cut.push({ tag: el.tagName.toLowerCase(), cls: String(el.className || '').slice(0, 40),
                 text: (el.textContent || '').slice(0, 40), sw: el.scrollWidth, cw: el.clientWidth,
                 to: st.textOverflow });
    }
  }
  const frames = [...document.querySelectorAll('iframe')].map((f) => ({ src: f.getAttribute('src'), r: r2(f) }));
  return { vw, vh, dpr: devicePixelRatio, ready: document.readyState,
    fonts: document.fonts.status, on: document.body.classList.contains('on'),
    pane: pane ? r2(pane) : null, canvas: pane && pane.tagName === 'CANVAS'
      ? { w: pane.width, h: pane.height } : null,
    body: { sw: document.body.scrollWidth, sh: document.body.scrollHeight }, frames,
    over: over.slice(0, 24), cut: cut.slice(0, 24) };
})()`;

const main = async () => {
  const port = 9400 + Math.floor(Math.random() * 400);
  const profile = mkdtempSync(join(tmpdir(), 'tanktok-proof-'));
  const chrome = spawn(job.chrome || '/usr/bin/google-chrome', [
    '--headless=new', `--remote-debugging-port=${port}`, `--user-data-dir=${profile}`,
    '--no-first-run', '--no-default-browser-check', '--disable-extensions',
    '--disable-dev-shm-usage', '--hide-scrollbars', '--force-device-scale-factor=1',
    // One renderer for the harness page and its iframes, so the frozen clock
    // (a per-document CDP script) reaches the frames and a still is repeatable.
    '--disable-features=IsolateOrigins,site-per-process',
    '--window-size=1280,1600', 'about:blank',
  ], { stdio: 'ignore' });

  const results = [];
  try {
    const sock = await waitForDevtools(port);
    const { ready, send, close } = cdp(sock);
    await ready;

    for (const shot of job.shots) {
      const { targetId } = await send('Target.createTarget', { url: 'about:blank' });
      const { sessionId } = await send('Target.attachToTarget', { targetId, flatten: true });
      const S = (m, p) => send(m, p, sessionId);
      await S('Page.enable');
      await S('Emulation.setDeviceMetricsOverride', {
        width: shot.w, height: shot.h, deviceScaleFactor: 1, mobile: false,
        screenWidth: shot.w, screenHeight: shot.h,
      });
      await S('Emulation.setDefaultBackgroundColorOverride', { color: { r: 0, g: 0, b: 0, a: 0 } });
      await S('Emulation.setEmulatedMedia', {
        media: '', features: [
          { name: 'prefers-reduced-motion', value: 'reduce' },
          { name: 'prefers-color-scheme', value: 'dark' },
        ],
      });
      if (shot.freezePerf) await S('Page.addScriptToEvaluateOnNewDocument', { source: FREEZE_PERF });

      await S('Page.navigate', { url: shot.url });
      const end = Date.now() + 8000;
      let metrics = null;
      while (Date.now() < end) {
        await sleep(150);
        try {
          const { result } = await S('Runtime.evaluate', {
            expression: 'document.readyState + "|" + document.fonts.status', returnByValue: true,
          });
          if (String(result.value) === 'complete|loaded') break;
        } catch {}
      }
      await sleep(shot.settle ?? 2200);
      // A second read after the settle: fonts and the first state frame settle late.
      const { result } = await S('Runtime.evaluate', { expression: METRICS, returnByValue: true });
      metrics = result.value;
      const { data } = await S('Page.captureScreenshot', {
        format: 'png', omitBackground: true, captureBeyondViewport: false,
      });
      const file = join(OUT, shot.name + '.png');
      writeFileSync(file, Buffer.from(data, 'base64'));
      results.push({ name: shot.name, url: shot.url, w: shot.w, h: shot.h, file, metrics });
      await send('Target.closeTarget', { targetId });
    }
    close();
  } finally {
    chrome.kill('SIGKILL');
  }
  process.stdout.write(JSON.stringify(results));
};

main().catch((e) => { console.error(String(e && e.stack || e)); process.exit(1); });
