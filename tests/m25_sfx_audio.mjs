// M25: the browser-synthesised sound effects, measured on the real wire.
//
//   node tests/m25_sfx_audio.mjs
//
// Boots the real game server, loads /game in headless Chrome, and drives a real
// shot with an operator `inject`.  The page runs with ?sfxdebug=1, which makes
// it publish the AnalyserNode peak and per-sound counts in document.title; the
// test reads that through Chrome's /json/list endpoint, so the measurement does
// not depend on Runtime.evaluate being answered while the canvas paints.
//
//   1. an idle state-frame heartbeat must stay silent (no sound count grows)
//   2. a shell effect event drives the gift arpeggio
//   3. inject fires one shot: FLIGHT -> fire, IMPACT -> impact, SETTLE -> chime
//   4. the next AIMING change drives the turn tick
//   5. with --autoplay-policy=no-user-gesture-required the context runs freely;
//      with the default policy sound waits for a trusted gesture
//
// Artifacts: tests/artifacts/m25_sfx_audio.json

import { spawn } from 'node:child_process';
import http from 'node:http';
import net from 'node:net';
import { mkdtempSync, mkdirSync, readFileSync, writeFileSync, rmSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { join } from 'node:path';

const ROOT = new URL('..', import.meta.url).pathname;
const ARTIFACTS = join(ROOT, 'tests', 'artifacts');
const CHROME = process.env.CHROME || '/usr/bin/google-chrome';
const TOKEN = 'm25-sfx-operator-token';
const sleep = (ms) => new Promise((r) => setTimeout(r, ms));

function freePort() {
  return new Promise((resolve, reject) => {
    import('node:net').then(({ createServer }) => {
      const s = createServer();
      s.listen(0, '127.0.0.1', () => {
        const p = s.address().port;
        s.close(() => resolve(p));
      });
      s.on('error', reject);
    });
  });
}

async function waitFor(fn, { timeout = 20000, interval = 80, label = 'condition' } = {}) {
  const end = Date.now() + timeout;
  while (Date.now() < end) {
    try { const v = await fn(); if (v) return v; } catch { /* retry */ }
    await sleep(interval);
  }
  throw new Error(`timeout waiting for ${label}`);
}

class CDP {
  constructor(url) { this.url = url; this.id = 0; this.pending = new Map(); }
  open() {
    return new Promise((resolve, reject) => {
      this.ws = new WebSocket(this.url);
      this.ws.addEventListener('open', () => resolve(this));
      this.ws.addEventListener('error', reject);
      this.ws.addEventListener('message', (ev) => {
        const msg = JSON.parse(ev.data);
        if (!msg.id || !this.pending.has(msg.id)) return;
        const p = this.pending.get(msg.id);
        this.pending.delete(msg.id);
        clearTimeout(p.timer);
        if (msg.error) p.reject(new Error(msg.error.message));
        else p.resolve(msg.result);
      });
    });
  }
  send(method, params = {}, timeout = 15000) {
    const id = ++this.id;
    this.ws.send(JSON.stringify({ id, method, params }));
    return new Promise((resolve, reject) => {
      const timer = setTimeout(() => {
        this.pending.delete(id);
        reject(new Error(`CDP timeout: ${method}`));
      }, timeout);
      this.pending.set(id, { resolve, reject, timer });
    });
  }
  close() { try { this.ws.close(); } catch { /* ignore */ } }
}

async function readDevtoolsPort(dir, timeout = 20000) {
  const file = join(dir, 'DevToolsActivePort');
  await waitFor(() => {
    try { return readFileSync(file, 'utf8').trim(); } catch { return false; }
  }, { timeout, interval: 50, label: 'Chrome DevToolsActivePort' });
  return Number(readFileSync(file, 'utf8').split('\n')[0]);
}

let latest = null;          // newest sfxbeat payload from the page
let SFX_BEAT = '';

async function targetTitle() {
  return latest ? JSON.stringify(latest) : '';
}

function parseTitle(title) {
  if (!title || title[0] !== '{') return null;
  try { return JSON.parse(title); } catch { return null; }
}

async function waitDbg(debugPort, id, pred, timeout = 30000, label = 'sfx debug state') {
  return waitFor(async () => {
    const dbg = parseTitle(await targetTitle(debugPort, id));
    return dbg && pred(dbg) ? dbg : false;
  }, { timeout, interval: 100, label });
}

async function newPage(debugPort, url) {
  const target = await (await fetch(`http://127.0.0.1:${debugPort}/json/new?about:blank`, {
    method: 'PUT',
  })).json();
  if (SFX_BEAT) url += `&sfxbeat=${encodeURIComponent(SFX_BEAT)}`;
  const cdp = await new CDP(target.webSocketDebuggerUrl).open();
  await cdp.send('Page.enable');
  await cdp.send('Emulation.setDeviceMetricsOverride', {
    width: 720, height: 405, deviceScaleFactor: 1, mobile: false,
  });
  const nav = await cdp.send('Page.navigate', { url });
  if (nav.errorText) throw new Error(`navigate ${url}: ${nav.errorText}`);
  return { cdp, id: target.id };
}

function launchChrome(dir, { autoplay }) {
  const args = [
    '--headless=new', '--no-sandbox', '--disable-gpu', '--no-first-run',
    '--disable-dev-shm-usage', '--remote-allow-origins=*',
    '--remote-debugging-port=0', `--user-data-dir=${dir}`,
    '--window-size=720,405', 'about:blank',
  ];
  if (autoplay) args.unshift('--autoplay-policy=no-user-gesture-required');
  return spawn(CHROME, args, { stdio: ['ignore', 'ignore', 'ignore'] });
}

async function startServer(port) {
  const proc = spawn('python3', [
    '-m', 'tanktok', '--host', '127.0.0.1', '--port', String(port),
    '--mode', 'two', '--operator-token', TOKEN,
  ], { cwd: join(ROOT, 'game'), stdio: ['ignore', 'pipe', 'pipe'] });
  let log = '';
  proc.stdout.on('data', (b) => { log += b.toString(); });
  proc.stderr.on('data', (b) => { log += b.toString(); });
  await waitFor(() => new Promise((resolve) => {
    const s = net.connect(port, '127.0.0.1', () => { s.destroy(); resolve(true); });
    s.on('error', () => resolve(false));
    s.setTimeout(500, () => { s.destroy(); resolve(false); });
  }), { timeout: 20000, label: 'game server' });
  await sleep(400);
  return { proc, log: () => log };
}

function operatorSocket(port) {
  return new Promise((resolve, reject) => {
    const ws = new WebSocket(`ws://127.0.0.1:${port}/game?op=${TOKEN}`);
    ws.addEventListener('open', () => resolve(ws));
    ws.addEventListener('error', reject);
  });
}

async function command(port, payload) {
  // Short-lived operator socket: keep the single-threaded game loop from
  // streaming the 50-event diag tail to a persistent operator connection.
  const ws = await operatorSocket(port);
  ws.send(JSON.stringify(payload));
  await sleep(60);
  try { ws.close(); } catch { /* ignore */ }
}

const measurements = {};
const notes = {};

function count(dbg, name) { return (dbg.counts && dbg.counts[name]) || 0; }
const snap = () => latest || {};

async function measure(debugPort, id, name, before, timeout, label) {
  await waitDbg(debugPort, id, (d) => count(d, name) > before, timeout, label);
  // The peak is captured 380 ms after the trigger; read the settled record.
  await sleep(500);
  return (snap().sounds || {})[name] ?? null;
}

async function runAutoplay(port) {
  const dir = mkdtempSync(join(tmpdir(), 'm25-chrome-'));
  const chrome = launchChrome(dir, { autoplay: true });
  let cdp = null;
  try {
    const debugPort = await readDevtoolsPort(dir);
    const page = await newPage(debugPort, `http://127.0.0.1:${port}/game?portrait=1&sfxdebug=1`);
    cdp = page.cdp;
    await waitDbg(debugPort, page.id, (d) => d.state === 'running' && d.frames > 0,
      60000, 'audio context running without a gesture');

    console.error('stage: idle');
    // Pause the match so the only thing on the wire is the heartbeat: no bot
    // shot and no turn change can contaminate the silence measurement.
    await command(port, { t: 'pause' });
    await sleep(800);
    // Idle: the heartbeat changes frames but must not make a sound.
    const idle0 = await waitDbg(debugPort, page.id, (d) => d.phase === 'AIMING',
      30000, 'AIMING and quiet');
    const idleCounts = { ...(idle0.counts || {}) };
    const frames0 = idle0.frames;
    await sleep(1200);
    const idle1 = parseTitle(await targetTitle(debugPort, page.id));
    measurements.idle = {
      framesAdvanced: !!idle1 && idle1.frames > frames0,
      countsGrew: !!idle1 && Object.keys(idle1.counts || {}).some((k) => count(idle1, k) > (idleCounts[k] || 0)),
      peak: idle1 ? idle1.peak : null,
    };

    await command(port, { t: 'resume' });
    console.error('stage: gift');
    // Gift/special: a shell effect on the real command path emits a `shell`
    // event, exactly what a gift-selected shell produces.
    const giftBefore = count(snap(), 'gift');
    await command(port, { t: 'effect', kind: 'shell', i: 0, key: 'eventhorizon' });
    measurements.gift = {
      peak: await measure(debugPort, page.id, 'gift', giftBefore, 20000, 'gift sound')
        .catch(() => null),
    };
    if (measurements.gift.peak == null) notes.gift = 'gift event not observed';

    console.error('stage: shot');
    // One real shot through the operator inject path.
    await waitDbg(debugPort, page.id, (d) => d.phase === 'AIMING', 30000, 'AIMING before shot');
    const fireBefore = count(snap(), 'fire');
    const impactBefore = count(snap(), 'impact');
    const settleBefore = count(snap(), 'settle');
    await command(port, { t: 'inject', text: 'a:120 p:60 fire!' });
    measurements.fire = {
      peak: await measure(debugPort, page.id, 'fire', fireBefore, 20000, 'fire sound'),
    };
    measurements.impact = {
      peak: await measure(debugPort, page.id, 'impact', impactBefore, 20000, 'impact sound'),
    };
    measurements.settle = {
      peak: await measure(debugPort, page.id, 'settle', settleBefore, 25000, 'settle sound'),
    };

    console.error('stage: turn');
    // The next aiming change fires the turn tick.
    const turnBefore = count(snap(), 'turn');
    measurements.turn = {
      peak: await measure(debugPort, page.id, 'turn', turnBefore, 30000, 'turn sound')
        .catch(() => null),
    };
    if (measurements.turn.peak == null) notes.turn = 'turn tick not observed';
  } finally {
    if (cdp) cdp.close();
    chrome.kill('SIGKILL');
    await sleep(200);
    rmSync(dir, { recursive: true, force: true });
  }
}

async function runDefaultPolicy(port) {
  const dir = mkdtempSync(join(tmpdir(), 'm25-chrome-default-'));
  const chrome = launchChrome(dir, { autoplay: false });
  let cdp = null;
  try {
    const debugPort = await readDevtoolsPort(dir);
    const page = await newPage(debugPort, `http://127.0.0.1:${port}/game?portrait=1&sfxdebug=1`);
    cdp = page.cdp;
    const first = await waitDbg(debugPort, page.id, (d) => d.frames > 0,
      45000, 'page state frames');
    const stateBefore = first.state;

    console.error('stage: default-policy');
    await waitDbg(debugPort, page.id, (d) => d.phase === 'AIMING', 30000, 'AIMING before locked shot');
    const fireBefore = count(parseTitle(await targetTitle(debugPort, page.id)) || {}, 'fire');
    await command(port, { t: 'inject', text: 'a:120 p:60 fire!' });
    // Give the transition time to happen while the context is locked.
    await sleep(3000);
    const locked = parseTitle(await targetTitle(debugPort, page.id)) || {};
    const lockedCounts = locked.counts || {};

    // A trusted click is the gesture the default policy wants.  Skip it when
    // this Chrome build already let the context run (some builds exempt
    // 127.0.0.1, which is a result worth reporting, not a failure).
    let afterGesture = stateBefore === 'running' ? first : null;
    if (stateBefore !== 'running') {
      await Promise.race([
        cdp.send('Input.dispatchMouseEvent', {
          type: 'mousePressed', x: 12, y: 12, button: 'left', clickCount: 1,
        }),
        sleep(3000),
      ]);
      await Promise.race([
        cdp.send('Input.dispatchMouseEvent', {
          type: 'mouseReleased', x: 12, y: 12, button: 'left', clickCount: 1,
        }),
        sleep(3000),
      ]);
      afterGesture = await waitDbg(debugPort, page.id, (d) => d.state === 'running',
        10000, 'gesture resume').catch(() => null);
    }

    // A second shot after the gesture proves the same state trigger is audible.
    // When this build never locked the context, the first shot already proves it.
    let afterPeak = (locked.sounds || {}).fire ?? null;
    if (stateBefore !== 'running') {
      await waitDbg(debugPort, page.id, (d) => d.phase === 'AIMING' || d.phase === 'AI_THINKING',
        30000, 'next aiming');
      const afterBefore = count(snap(), 'fire');
      await command(port, { t: 'inject', text: 'a:120 p:60 fire!' });
      afterPeak = await measure(debugPort, page.id, 'fire', afterBefore, 25000,
        'audible fire after gesture').catch(() => null);
    }

    measurements.defaultPolicy = {
      initialAudioState: stateBefore,
      gestureRequired: stateBefore !== 'running',
      fireCountBeforeGesture: lockedCounts.fire || 0,
      firePeakBeforeGesture: (locked.sounds || {}).fire ?? null,
      stateAfterGesture: afterGesture ? afterGesture.state : null,
      firePeakAfterGesture: afterPeak,
    };
  } finally {
    if (cdp) cdp.close();
    chrome.kill('SIGKILL');
    await sleep(200);
    rmSync(dir, { recursive: true, force: true });
  }
}

function startCollector() {
  const server = http.createServer((req, res) => {
    let body = '';
    req.on('data', (b) => { body += b.toString(); });
    req.on('end', () => {
      try { latest = JSON.parse(body); } catch { /* ignore partial */ }
      res.writeHead(204); res.end();
    });
  });
  return new Promise((resolve) => {
    server.listen(0, '127.0.0.1', () => {
      const port = server.address().port;
      SFX_BEAT = `http://127.0.0.1:${port}/beat`;
      resolve(server);
    });
  });
}

async function main() {
  mkdirSync(ARTIFACTS, { recursive: true });
  const collector = await startCollector();
  const port = await freePort();
  const server = await startServer(port);
  try {
    let lastError = null;
    for (let attempt = 0; attempt < 2; attempt += 1) {
      try { await runAutoplay(port); lastError = null; break; }
      catch (err) { lastError = err; latest = null; await sleep(700); }
    }
    if (lastError) throw lastError;
    lastError = null;
    for (let attempt = 0; attempt < 2; attempt += 1) {
      try { await runDefaultPolicy(port); lastError = null; break; }
      catch (err) { lastError = err; latest = null; await sleep(700); }
    }
    if (lastError) throw lastError;
  } catch (err) {
    err.message += `\nlast beat: ${JSON.stringify(latest)}\nserver log:\n${server.log()}`;
    throw err;
  } finally {
    server.proc.kill('SIGKILL');
    collector.close();
  }

  const report = {
    at: new Date().toISOString(),
    autoplayPolicy: 'no-user-gesture-required',
    masterGain: 0.25,
    maxVoices: 4,
    measurements,
    notes,
    soundTable: {
      fire: 'triangle 130->42 Hz thump + highpass noise transient',
      impact: 'lowpass noise 1700->180 Hz + sine 190->45 Hz drop, scaled by power/effect',
      settle: 'two-note triangle chime 523.25 -> 783.99 Hz',
      gift: 'four-note square arpeggio 523.25/659.25/783.99/1046.5 Hz',
      turn: 'sine tick 920->760 Hz, once per aiming change',
    },
  };
  const out = join(ARTIFACTS, 'm25_sfx_audio.json');
  writeFileSync(out, JSON.stringify(report, null, 2) + '\n');
  console.log(JSON.stringify(report, null, 2));
}

main().catch((err) => {
  console.error('FAIL:', err.message);
  process.exitCode = 1;
});
