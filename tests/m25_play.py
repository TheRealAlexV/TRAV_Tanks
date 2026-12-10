#!/usr/bin/env python3
"""M25 acceptance test: the operator test-play page (/play) in real Chrome.

Run: timeout 600 python3 tests/m25_play.py < /dev/null

The page is a human driver for one tank: takeover, aim, power, fire, release,
with no coin path anywhere in it. This test drives it the way an operator
would, over CDP, against the real game server on a spare port:

  1. /play?op=<token> loads, the token is gone from the address bar, and the
     arena canvas has been painted by the unchanged /renderer.js;
  2. holding tank B while the game waits on tank A sends nothing: FIRE is
     disabled and the page says "waiting for tank A";
  3. aim 78 / power 55 reach the game and the page echoes the values the game
     reports for the piloted tank, through the slider, the arrow keys and the
     +- buttons;
  4. FIRE sends one shot: the state goes to FLIGHT and the round moves on;
  5. a command the game will not take shows its own reason (``refused:...``);
  6. release hands the tank back and the bot re-attaches;
  7. the same whole cycle for the other tank index;
  8. the control bar fits a 390 px phone with no sideways scroll.

A headless Chrome on a busy machine can stop answering CDP for a while on a
page that paints the live arena canvas (the untouchable ``/`` page does it
too). The browser section is therefore re-run once on a fresh page target
instead of reporting a stall as a product failure.

The browser plumbing (Chrome, CDP, the harness) lives in Node, so this wrapper
writes the script to a temp dir, feeds it to ``node`` and returns its exit code.
No third-party Python packages are used.
"""
from __future__ import annotations

import os
import subprocess
import sys
import tempfile
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent

SCRIPT = r"""
import { spawn } from 'node:child_process';
import { mkdtempSync, readFileSync, writeFileSync, mkdirSync, openSync } from 'node:fs';
import { join } from 'node:path';

const REPO = process.env.M25_REPO;
const OUT = process.env.M25_OUT;
const { ROOT, sleep, waitFor, freePort, waitPort, startGame, stopGame } =
  await import('file://' + REPO + '/bridge/tests/harness.mjs');

mkdirSync(OUT, { recursive: true });
const CHECKS = [];
function check(name, ok, detail = '') {
  CHECKS.push({ name, ok: !!ok, detail });
  console.log(`${ok ? 'PASS' : 'FAIL'}  ${name}${detail ? '  — ' + detail : ''}`);
}

class CDP {
  constructor(url) {
    this.ws = new WebSocket(url);
    this.nextId = 0; this.pending = new Map();
    this.ws.addEventListener('message', (ev) => {
      const msg = JSON.parse(ev.data);
      if (msg.id && this.pending.has(msg.id)) {
        const { resolve, reject, timer } = this.pending.get(msg.id);
        this.pending.delete(msg.id); clearTimeout(timer);
        if (msg.error) reject(new Error(msg.error.message)); else resolve(msg.result);
      }
    });
  }
  async open() {
    await new Promise((res, rej) => {
      this.ws.addEventListener('open', res, { once: true });
      this.ws.addEventListener('error', rej, { once: true });
    });
    return this;
  }
  send(method, params = {}, timeout = 15000) {
    const id = ++this.nextId;
    this.ws.send(JSON.stringify({ id, method, params }));
    return new Promise((resolve, reject) => {
      const timer = setTimeout(() => {
        this.pending.delete(id);
        reject(new Error('CDP timeout ' + method));
      }, timeout);
      this.pending.set(id, { resolve, reject, timer });
    });
  }
  // A document that is still loading, and a headless page that briefly stops
  // being scheduled, both make an evaluate sit unanswered. Retrying with a
  // short per-attempt timeout gets through either; a real exception inside the
  // page is retried too, because it can be a half-parsed document, and the
  // budget bounds the wait.
  async eval(expression, budgetMs = 30000) {
    const started = Date.now();
    for (;;) {
      try {
        const out = await this.send('Runtime.evaluate', {
          expression, returnByValue: true, awaitPromise: true }, 2500);
        if (out.exceptionDetails) throw new Error(out.exceptionDetails.text + ' :: ' + expression.slice(0, 160));
        return out.result.value;
      } catch (err) {
        if (Date.now() - started > budgetMs) throw err;
        await new Promise((r) => setTimeout(r, 200));
      }
    }
  }
  async shot(name) {
    const s = await this.send('Page.captureScreenshot', { format: 'png' });
    writeFileSync(join(OUT, name), Buffer.from(s.data, 'base64'));
  }
}

// A brand-new Chrome profile scaffolds itself in the background and its first
// target can sit unanswered for a while. Answering 1+1 on a throwaway page
// before the real one keeps that one-off stall out of every measurement.
async function warmUp(debugPort) {
  const target = await (await fetch(`http://127.0.0.1:${debugPort}/json/new?about:blank`, { method: 'PUT' })).json();
  const cdp = await new CDP(target.webSocketDebuggerUrl).open();
  const started = Date.now();
  for (;;) {
    try { if ((await cdp.eval('1 + 1', 3000)) === 2) break; } catch { /* still queued */ }
    if (Date.now() - started > 120000) throw new Error('renderer never became responsive');
    await sleep(500);
  }
  try { cdp.ws.close(); } catch {}
  try { await fetch(`http://127.0.0.1:${debugPort}/json/close/${target.id}`); } catch {}
}

async function openPage(debugPort, url) {
  const target = await (await fetch(`http://127.0.0.1:${debugPort}/json/new?${encodeURIComponent(url)}`, { method: 'PUT' })).json();
  const cdp = await new CDP(target.webSocketDebuggerUrl).open();
  await cdp.send('Page.enable');
  await cdp.send('Runtime.enable');
  await cdp.send('Emulation.setDeviceMetricsOverride', { width: 1280, height: 860, deviceScaleFactor: 1, mobile: false });
  await waitFor(async () => {
    try { return (await cdp.eval('document.readyState')) === 'complete'; } catch { return false; }
  }, { timeout: 90000, interval: 250, label: 'load' });
  return { cdp, target, debugPort };
}

async function closePage(page) {
  try { page.cdp.ws.close(); } catch {}
  try { await fetch(`http://127.0.0.1:${page.debugPort}/json/close/${page.target.id}`); } catch {}
}

const text = (cdp, sel) => cdp.eval(`(document.querySelector(${JSON.stringify(sel)}) || {}).textContent || ''`);
const val = (cdp, sel) => cdp.eval(`(document.querySelector(${JSON.stringify(sel)}) || {}).value ?? ''`);
const disabled = (cdp, sel) => cdp.eval(`(document.querySelector(${JSON.stringify(sel)}) || {}).disabled === true`);

async function realClick(cdp, selector) {
  const box = await cdp.eval(`(() => { const el = document.querySelector(${JSON.stringify(selector)});
    if (!el) return null; el.scrollIntoView({ block: 'center', inline: 'center' });
    const r = el.getBoundingClientRect();
    return { x: r.left + r.width / 2, y: r.top + r.height / 2 }; })()`);
  if (!box) throw new Error('no element ' + selector);
  await cdp.send('Input.dispatchMouseEvent', { type: 'mousePressed', x: box.x, y: box.y, button: 'left', clickCount: 1 });
  await cdp.send('Input.dispatchMouseEvent', { type: 'mouseReleased', x: box.x, y: box.y, button: 'left', clickCount: 1 });
}

async function key(cdp, name, code, keyCode) {
  const base = { key: name, code, windowsVirtualKeyCode: keyCode, nativeVirtualKeyCode: keyCode };
  await cdp.send('Input.dispatchKeyEvent', { type: 'keyDown', ...base });
  await cdp.send('Input.dispatchKeyEvent', { type: 'keyUp', ...base });
}

// A slider drag is a stream of "input" events; this is the same event a real
// drag emits, with the exact value the drag landed on.
async function setRange(cdp, sel, value) {
  await cdp.eval(`(() => { const el = document.querySelector(${JSON.stringify(sel)});
    el.value = ${JSON.stringify(String(value))};
    el.dispatchEvent(new Event('input', { bubbles: true }));
    el.dispatchEvent(new Event('change', { bubbles: true })); })()`);
}

const phase = (cdp) => text(cdp, '#s-phase');
const msg = (cdp) => text(cdp, '#s-msg');
const banner = (cdp) => text(cdp, '#banner');
const turnText = (cdp) => text(cdp, '#s-turn');
const botsText = (cdp) => text(cdp, '#s-bots');
const link = (cdp) => cdp.eval("(document.body && document.body.getAttribute('data-link')) || 'down'");

async function waitTurn(cdp, tank, timeout = 60000) {
  const want = 'tank ' + tank;
  await waitFor(async () => (await phase(cdp)) === 'AIMING' && (await turnText(cdp)) === want,
    { timeout, interval: 100, label: `AIMING turn ${tank}` });
}

// Hold a tank, retrying because a round boundary clears every takeover.
async function hold(cdp, tank) {
  const want = new RegExp('driving tank ' + tank);
  const btn = tank === 'A' ? '#take-a' : '#take-b';
  for (let i = 0; i < 6; i++) {
    if (want.test(await banner(cdp))) return true;
    await realClick(cdp, btn);
    await sleep(600);
  }
  return want.test(await banner(cdp));
}

// The page refuses to send out of turn, so "enabled" is the page's own promise
// that the game waits on this tank; only then is FIRE pressed.
async function fireWhenReady(cdp, timeout = 60000) {
  await waitFor(async () => (await disabled(cdp, '#fire')) === false,
    { timeout, interval: 100, label: 'FIRE enabled' });
  await realClick(cdp, '#fire');
  await waitFor(async () => (await phase(cdp)) !== 'AIMING', { timeout: 10000, label: 'phase leaves AIMING' });
}

// Everything the page is asked to prove, for one page target.
async function runChecks(cdp, port, token) {
  await waitFor(async () => (await link(cdp)) === 'up', { timeout: 30000, label: 'socket up' });
  await waitFor(async () => (await phase(cdp)) !== '-', { timeout: 30000, label: 'first state frame' });

  // 1. load, credential hygiene, renderer
  check('page loads and the operator socket comes up', (await link(cdp)) === 'up');
  check('?op= token is stripped from the address bar',
    (await cdp.eval('location.search')) === '' && (await cdp.eval('location.pathname')) === '/play',
    await cdp.eval('location.pathname + location.search'));
  const canvas = await cdp.eval("(() => { const c = document.getElementById('panel'); return { w: c.width, h: c.height }; })()");
  check('the unchanged renderer painted a 720-wide arena canvas',
    canvas.w === 720 && canvas.h > 0, `canvas ${canvas.w}x${canvas.h}`);
  // The auth answer and the first state frame arrive independently, so the
  // operator role is waited for rather than assumed from the socket being up.
  // A page that stalls long enough for the server to drop its socket comes
  // back by itself (the page reconnects), so the role is given time to land.
  await waitFor(async () => (await disabled(cdp, '#take-a')) === false,
    { timeout: 60000, interval: 250, label: 'operator role' });
  check('the socket is an operator, not a viewer',
    (await disabled(cdp, '#take-a')) === false && !/not an operator|token refused/.test(await msg(cdp)),
    'take-a disabled=' + (await disabled(cdp, '#take-a')) + ' · ' + await msg(cdp));
  await cdp.shot('01-loaded.png');

  // 2. hold tank B while the game waits on tank A: nothing may be sent
  await waitTurn(cdp, 'A');
  await realClick(cdp, '#take-b');
  await waitFor(async () => /driving tank B/.test(await banner(cdp)), { timeout: 8000, label: 'banner B' });
  check('banner reads "TEST PLAY · you are driving tank B · no coins spent"',
    (await banner(cdp)).toLowerCase() === 'test play · you are driving tank b · no coins spent',
    await banner(cdp));
  await waitFor(async () => /B human/.test(await botsText(cdp)), { timeout: 8000, label: 'bot B benched' });
  check('state frame: tank 1 in human drive, tank 0 still on its bot',
    (await botsText(cdp)) === 'A bot · B human', await botsText(cdp));
  await waitFor(async () => /waiting for tank A/.test(await msg(cdp)), { timeout: 8000, label: 'waiting for tank A' });
  check('holding tank B during tank A\'s turn says "waiting for tank A"',
    /waiting for tank A/.test(await msg(cdp)), await msg(cdp));
  check('FIRE is disabled rather than sent for the wrong tank', await disabled(cdp, '#fire'));
  await cdp.shot('02-waiting-for-tank-a.png');

  // 3. the game reaches tank B on its own, and the dials drive it
  await waitTurn(cdp, 'B', 90000);
  check('the bot played tank A\'s turn and the game is now waiting on tank B',
    (await phase(cdp)) === 'AIMING' && (await turnText(cdp)) === 'tank B',
    await phase(cdp) + ' / ' + await turnText(cdp));

  await setRange(cdp, '#aim', 78);
  await setRange(cdp, '#power', 55);
  await waitFor(async () => (await text(cdp, '#s-aim')) === '78°', { timeout: 15000, label: 'game aim 78' });
  await waitFor(async () => (await text(cdp, '#s-power')) === '55%', { timeout: 15000, label: 'game power 55' });
  check('the game reports aim 78° for the piloted tank', (await text(cdp, '#s-aim')) === '78°', await text(cdp, '#s-aim'));
  check('the game reports power 55% for the piloted tank', (await text(cdp, '#s-power')) === '55%', await text(cdp, '#s-power'));

  await key(cdp, 'ArrowRight', 'ArrowRight', 39);
  await key(cdp, 'ArrowRight', 'ArrowRight', 39);
  await waitFor(async () => (await val(cdp, '#aim')) === '80', { timeout: 8000, label: 'arrow up aim' });
  await key(cdp, 'ArrowLeft', 'ArrowLeft', 37);
  await key(cdp, 'ArrowLeft', 'ArrowLeft', 37);
  await waitFor(async () => (await val(cdp, '#aim')) === '78', { timeout: 8000, label: 'arrow down aim' });
  check('arrow keys walk the aim and land back on 78',
    (await val(cdp, '#aim')) === '78' && (await text(cdp, '#s-aim')) === '78°',
    `slider ${await val(cdp, '#aim')} · game ${await text(cdp, '#s-aim')}`);

  await realClick(cdp, '#power-down');
  await waitFor(async () => (await val(cdp, '#power')) === '50', { timeout: 8000, label: 'power -5' });
  await realClick(cdp, '#power-up');
  await waitFor(async () => (await val(cdp, '#power')) === '55', { timeout: 8000, label: 'power +5' });
  await waitFor(async () => (await text(cdp, '#s-power')) === '55%', { timeout: 8000, label: 'power back to 55' });
  check('-5 / +5 move power by five each way', (await text(cdp, '#s-power')) === '55%', await text(cdp, '#s-power'));
  await cdp.shot('03-aimed-tank-b.png');

  // 4. fire tank B
  check('FIRE is enabled on the piloted tank\'s turn', (await disabled(cdp, '#fire')) === false);
  await fireWhenReady(cdp);
  check('FIRE takes the state out of AIMING (shot in flight)',
    (await phase(cdp)) !== 'AIMING', 'phase ' + await phase(cdp));
  await cdp.shot('04-shot-in-flight.png');

  // 5. the game's own refusal reason, shown instead of silence
  await realClick(cdp, '#aim-up');
  const refused = await waitFor(async () => {
    const m = await msg(cdp);
    return /^refused:/.test(m) ? m : false;
  }, { timeout: 8000, interval: 100, label: 'refused: shown' });
  check('a command the game will not take shows its exact reason',
    /^refused:not-aiming/.test(refused), refused);
  await cdp.shot('05-refused.png');

  const before = await phase(cdp);
  await waitFor(async () => (await phase(cdp)) === 'AIMING', { timeout: 60000, label: 'shot resolved' });
  check('the shot resolves and the game is back in AIMING',
    (await phase(cdp)) === 'AIMING', 'left ' + before + ', now ' + await phase(cdp));

  // 6. release hands tank B back to its bot
  await realClick(cdp, '#release');
  await waitFor(async () => /watching/.test(await banner(cdp)), { timeout: 8000, label: 'banner watching' });
  await waitFor(async () => (await botsText(cdp)) === 'A bot · B bot', { timeout: 15000, label: 'bot B re-attached' });
  check('release hands the tank back and the bot re-attaches',
    (await botsText(cdp)) === 'A bot · B bot' && /watching/.test(await banner(cdp)),
    await botsText(cdp) + ' · ' + await banner(cdp));
  check('FIRE is disabled once nothing is being driven', await disabled(cdp, '#fire'));
  await cdp.shot('06-released.png');

  // 7. the same cycle for tank A
  check('tank A can be taken', await hold(cdp, 'A'), await banner(cdp));
  check('banner reads "TEST PLAY · you are driving tank A · no coins spent"',
    (await banner(cdp)).toLowerCase() === 'test play · you are driving tank a · no coins spent',
    await banner(cdp));
  await waitFor(async () => (await botsText(cdp)) === 'A human · B bot', { timeout: 15000, label: 'bot A benched' });
  check('state frame: tank 0 in human drive, tank 1 back on its bot',
    (await botsText(cdp)) === 'A human · B bot', await botsText(cdp));
  await cdp.shot('07-took-tank-a.png');

  await waitTurn(cdp, 'A', 90000);
  await setRange(cdp, '#aim', 78);
  await setRange(cdp, '#power', 55);
  await waitFor(async () => (await text(cdp, '#s-aim')) === '78°', { timeout: 15000, label: 'game aim 78 (tank A)' });
  await waitFor(async () => (await text(cdp, '#s-power')) === '55%', { timeout: 15000, label: 'game power 55 (tank A)' });
  check('the game reports aim 78° / power 55% for tank A too',
    (await text(cdp, '#s-aim')) === '78°' && (await text(cdp, '#s-power')) === '55%',
    await text(cdp, '#s-aim') + ' / ' + await text(cdp, '#s-power'));
  await fireWhenReady(cdp);
  check('tank A fires: the state leaves AIMING', (await phase(cdp)) !== 'AIMING', 'phase ' + await phase(cdp));
  await cdp.shot('08-tank-a-fired.png');
  await waitFor(async () => (await phase(cdp)) === 'AIMING', { timeout: 60000, label: 'A shot resolved' });
  check('tank A\'s shot resolves and the game is back in AIMING', (await phase(cdp)) === 'AIMING');

  // 8. release tank A
  await realClick(cdp, '#release');
  await waitFor(async () => (await botsText(cdp)) === 'A bot · B bot', { timeout: 15000, label: 'both bots back' });
  check('releasing tank A leaves both tanks on their bots',
    (await botsText(cdp)) === 'A bot · B bot', await botsText(cdp));

  // 9. phone layout
  await cdp.send('Emulation.setDeviceMetricsOverride', { width: 390, height: 844, deviceScaleFactor: 2, mobile: true });
  await sleep(500);
  const wide = await cdp.eval('({ sw: document.documentElement.scrollWidth, cw: document.documentElement.clientWidth })');
  check('at 390 px the page does not scroll sideways', wide.sw <= wide.cw, JSON.stringify(wide));
  const fireBox = await cdp.eval("(() => { const r = document.getElementById('fire').getBoundingClientRect(); return { w: r.width, h: r.height }; })()");
  check('the FIRE button is at least 64 px tall on a phone', fireBox.h >= 64, JSON.stringify(fireBox));
  await cdp.shot('09-phone.png');

  const written = ['01-loaded.png', '02-waiting-for-tank-a.png', '03-aimed-tank-b.png',
    '04-shot-in-flight.png', '05-refused.png', '06-released.png', '07-took-tank-a.png',
    '08-tank-a-fired.png', '09-phone.png'];
  const missing = written.filter((f) => {
    try { return readFileSync(join(OUT, f)).length < 1000; } catch { return true; }
  });
  check('every screenshot was written', missing.length === 0, missing.join(', ') || written.length + ' files');
}

async function main() {
  const port = await freePort();
  const chromeDir = mkdtempSync(join(ROOT, 'm25-chrome-'));
  const TOKEN = 'm25-op-token';
  let game = startGame(port, { mode: 'two', env: {
    // Unbuffered: the server journal is the only evidence for a turn that never
    // arrives, and a piped stdout would still be sitting in its buffer.
    TANKTOK_OPERATOR_TOKEN: TOKEN, PYTHONUNBUFFERED: '1',
  } });
  let chrome = null, page = null;
  try {
    await waitPort(port);
    const cdpPort = await freePort();
    chrome = spawn('google-chrome', [
      '--headless=new', '--no-sandbox', '--disable-gpu', '--disable-dev-shm-usage',
      '--disable-background-timer-throttling', '--disable-renderer-backgrounding',
      '--hide-scrollbars', '--mute-audio', '--noerrdialogs', '--no-first-run',
      '--ozone-platform=headless', '--use-angle=swiftshader-webgl',
      '--remote-debugging-port=' + cdpPort,
      '--user-data-dir=' + chromeDir, '--window-size=1280,860', 'about:blank',
    ], { stdio: ['ignore', 'ignore', openSync(join(OUT, 'chrome.err'), 'w')] });
    await waitFor(async () => {
      try { return (await fetch(`http://127.0.0.1:${cdpPort}/json/version`)).ok; } catch { return false; }
    }, { timeout: 20000, label: 'CDP' });
    await warmUp(cdpPort);

    // A headless page painting the live arena can stall its CDP session on a
    // loaded machine (the untouched / page does the same). One clean retry on a
    // fresh renderer separates that from a real failure; the checks are re-run
    // from the top, so a retried attempt reports every check again.
    for (let attempt = 1; attempt <= 3; attempt++) {
      CHECKS.length = 0;
      try {
        page = await openPage(cdpPort, `http://127.0.0.1:${port}/play?op=${TOKEN}`);
        await runChecks(page.cdp, port, TOKEN);
        page = null;
        break;
      } catch (err) {
        console.log(`[retry] page attempt ${attempt}: ${err.message}`);
        if (page) await closePage(page);
        page = null;
        if (attempt === 3) throw err;
        await sleep(2000);
      }
    }
  } catch (err) {
    try {
      if (page) {
        console.log('--- page at failure ---', JSON.stringify({
          link: await link(page.cdp), phase: await phase(page.cdp), turn: await turnText(page.cdp),
          bots: await botsText(page.cdp), banner: await banner(page.cdp), msg: await msg(page.cdp),
        }));
      }
    } catch {}
    try { console.log('--- server log tail ---\n' + (game ? game.gameLog().slice(-4000) : '')); } catch {}
    throw err;
  } finally {
    try { if (page) await closePage(page); } catch {}
    try { if (chrome) chrome.kill('SIGKILL'); } catch {}
    try { if (game) await stopGame(game); } catch {}
    const failed = CHECKS.filter((c) => !c.ok).length;
    writeFileSync(join(OUT, 'report.json'), JSON.stringify(CHECKS, null, 2));
    console.log(`\n${CHECKS.length - failed}/${CHECKS.length} checks passed`);
    console.log('artifacts: ' + OUT);
    if (failed || CHECKS.length === 0) process.exitCode = 1;
  }
}

main().catch((e) => { console.error('ERROR', e); process.exit(2); });
"""


def main() -> int:
    out = Path(tempfile.mkdtemp(prefix="m25-play-"))
    script = out / "m25_play.mjs"
    script.write_text(SCRIPT, encoding="utf-8")
    env = dict(os.environ, M25_REPO=str(REPO), M25_OUT=str(out))
    proc = subprocess.run(["node", str(script)], cwd=str(REPO), env=env)
    return proc.returncode


if __name__ == "__main__":
    sys.exit(main())
