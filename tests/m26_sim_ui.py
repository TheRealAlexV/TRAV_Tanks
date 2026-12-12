#!/usr/bin/env python3
"""M26 acceptance test: the operator console's Simulator panel, in real Chrome.

Run: timeout 420 python3 tests/m26_sim_ui.py < /dev/null

Everything is real: the game server on a free port, the bridge in the same node
process the page is driven from, and the page itself in headless Chrome over
CDP.  The bridge is wired to a fake TikBox socket so one *live* gift can be
published beside the simulated ones, which is how the SIM chip is proved to be
a distinction and not decoration.

Checks, one printed PASS/FAIL line each:

  1. the banner is on screen, word for word, and the panel reads "sim ready";
  2. fill 8 seats eight viewers, and the names and teams shown are the ones the
     game's own roster now carries;
  3. the live fake-viewer count reads 8;
  4. a simulated gift lands in Activity with a SIM chip and is not mistaken for
     the live gift published beside it;
  5. a chat from the controller fires (the panel sends the name the frame says
     holds the tank), and the row says so;
  6. a like burst, a Money Gun and a Future Encounter each land badged SIM;
  7. clear removes exactly the eight simulated viewers and says 8, leaving the
     live viewer alone;
  8. a bad count is refused in the server's own words and seats nobody;
  9. hide simulated empties the tail of simulated rows and brings them back;
 10. history rows carry the same SIM chip;
 11. a stream filter that is not sim-safe raises the panel's note;
 12. at 390 px the page does not scroll sideways;
 13. with the game stopped every simulator control is disabled;
 14. 1-coin test pricing: a switch in the Simulator section that shows only the
     mode the 0x03 frame reports; on, it raises the amber note on the panel,
     in the operator strip and in the match strip; a refusal (an invalid mode
     sent from the console's own socket) shows the server's reason and leaves
     the switch on the server's mode; off clears every surface; keyboard and
     390 px are covered.

Screenshots land beside this run's temporary directory (M26_OUT).  No
third-party Python packages: the browser plumbing is Node.
"""
from __future__ import annotations

import os
import subprocess
import sys
import tempfile
from pathlib import Path

HERE = Path(__file__).resolve().parent
REPO = HERE.parent

SCRIPT = r"""
import assert from 'node:assert/strict';
import { spawn } from 'node:child_process';
import { mkdirSync, mkdtempSync, readFileSync, writeFileSync } from 'node:fs';
import { join } from 'node:path';

const REPO = process.env.M26_REPO;
const OUT = process.env.M26_OUT;
const DB = process.env.M26_DB;
const { ROOT, sleep, waitFor, freePort, waitPort, startGame, stopGame,
        startFakeTikBox, envelope, STREAM } = await import('file://' + REPO + '/bridge/tests/harness.mjs');
const { createBridge } = await import('file://' + REPO + '/bridge/index.mjs');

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
  async open() { await new Promise((res, rej) => {
    this.ws.addEventListener('open', res, { once: true });
    this.ws.addEventListener('error', rej, { once: true });
  }); return this; }
  send(method, params = {}, timeout = 15000) {
    const id = ++this.nextId;
    this.ws.send(JSON.stringify({ id, method, params }));
    return new Promise((resolve, reject) => {
      const timer = setTimeout(() => { this.pending.delete(id); reject(new Error('CDP timeout ' + method)); }, timeout);
      this.pending.set(id, { resolve, reject, timer });
    });
  }
  async eval(expression) {
    const out = await this.send('Runtime.evaluate', { expression, returnByValue: true, awaitPromise: true });
    if (out.exceptionDetails) throw new Error(out.exceptionDetails.text + ' :: ' + expression.slice(0, 160));
    return out.result.value;
  }
  async shot(name) {
    const s = await this.send('Page.captureScreenshot', { format: 'png', fromSurface: true });
    writeFileSync(join(OUT, name), Buffer.from(s.data, 'base64'));
  }
}

async function readPort(dir) {
  const f = join(dir, 'DevToolsActivePort');
  await waitFor(() => { try { return readFileSync(f, 'utf8').trim(); } catch { return false; } },
    { timeout: 15000, interval: 50, label: 'DevToolsActivePort' });
  return Number(readFileSync(f, 'utf8').split('\n')[0]);
}
async function openPage(debugPort, url) {
  const target = await (await fetch(`http://127.0.0.1:${debugPort}/json/new?about:blank`, { method: 'PUT' })).json();
  const cdp = await new CDP(target.webSocketDebuggerUrl).open();
  await cdp.send('Page.enable'); await cdp.send('Runtime.enable');
  await cdp.send('Emulation.setDeviceMetricsOverride', { width: 1280, height: 1600, deviceScaleFactor: 1, mobile: false });
  if (url) {
    await cdp.send('Page.navigate', { url });
    await waitFor(async () => (await cdp.eval('document.readyState')) === 'complete',
      { timeout: 10000, interval: 50, label: 'load' });
  }
  return cdp;
}
const text = (cdp, sel) =>
  cdp.eval(`(document.querySelector(${JSON.stringify(sel)}) || {}).textContent || ''`);
const count = (cdp, sel) => cdp.eval(`document.querySelectorAll(${JSON.stringify(sel)}).length`);

async function realClick(cdp, selector) {
  const box = await cdp.eval(`(() => { const el = document.querySelector(${JSON.stringify(selector)});
    if (!el) return null; el.scrollIntoView({ block: 'center', inline: 'center' });
    const r = el.getBoundingClientRect();
    return { x: r.left + r.width / 2, y: r.top + r.height / 2 }; })()`);
  if (!box) throw new Error('no element ' + selector);
  for (const type of ['mousePressed', 'mouseReleased']) {
    await cdp.send('Input.dispatchMouseEvent', { type, x: box.x, y: box.y, button: 'left', clickCount: 1 });
  }
}

/** Type into a field the way a keyboard would, replacing whatever is selected. */
async function typeInto(cdp, selector, value) {
  await realClick(cdp, selector);
  await cdp.eval(`(() => { const el = document.querySelector(${JSON.stringify(selector)});
    el.focus(); if (el.select) { el.select(); } return true; })()`);
  await cdp.send('Input.insertText', { text: String(value) });
}

async function choose(cdp, selector, value) {
  return cdp.eval(`(() => { const el = document.querySelector(${JSON.stringify(selector)});
    el.value = ${JSON.stringify(value)};
    el.dispatchEvent(new Event('input', { bubbles: true }));
    el.dispatchEvent(new Event('change', { bubbles: true }));
    return el.value; })()`);
}

/** Every Activity row as the page draws it, newest first. */
const rowsNow = (cdp) => cdp.eval(`[...document.querySelectorAll('#diag-live .diag-row')].map((r) => ({
  kind: r.getAttribute('data-kind'), sim: r.getAttribute('data-sim'),
  chip: !!r.querySelector('.simchip'),
  who: (r.querySelector('.who') || {}).textContent || '',
  detail: (r.querySelector('.detail') || {}).textContent || '',
  out: (r.querySelector('.out') || {}).textContent || ''
}))`);

async function waitRow(cdp, predicate, label) {
  let seen = [];
  return waitFor(async () => {
    seen = await rowsNow(cdp);
    return seen.find(predicate) || false;
  }, { timeout: 8000, interval: 60, label }).catch(() => { throw new Error('row not found: ' + label + ' :: ' + JSON.stringify(seen)); });
}

async function main() {
  const port = await freePort();
  const chromeDir = mkdtempSync(join(ROOT, 'm26-chrome-'));
  const TOKEN = 'm26-op-token';
  const BRIDGE = 'm26-bridge-token';
  let game = startGame(port, { mode: 'two', env: {
    TANKTOK_OPERATOR_TOKEN: TOKEN, TANKTOK_BRIDGE_TOKEN: BRIDGE, TANKTOK_DB: DB
  } });
  let chrome = null, cdp = null, bridge = null, tikbox = null;
  let lastState = null;
  try {
    await waitPort(port);
    tikbox = await startFakeTikBox();
    bridge = createBridge({
      tikboxUrl: `ws://127.0.0.1:${tikbox.port}/ws`,
      streamId: STREAM,
      gameUrl: `ws://127.0.0.1:${port}/game`,
      bridgeToken: BRIDGE,
      dbPath: DB,
      log: () => {},
    });
    bridge.events.on('state', (s) => { lastState = s; });
    await Promise.race([bridge.start(), sleep(15000).then(() => { throw new Error('bridge did not start'); })]);

    chrome = spawn('google-chrome', [
      '--headless=new', '--no-sandbox', '--disable-gpu', '--disable-dev-shm-usage',
      '--hide-scrollbars', '--no-first-run', '--no-default-browser-check',
      '--remote-allow-origins=*', '--remote-debugging-port=0',
      `--user-data-dir=${chromeDir}`, '--window-size=1280,1700', 'about:blank',
    ], { stdio: ['ignore', 'pipe', 'pipe'] });
    chrome.stdout.on('data', () => {}); chrome.stderr.on('data', () => {});
    const debugPort = await readPort(chromeDir);
    await waitFor(async () => { try { return (await fetch(`http://127.0.0.1:${debugPort}/json/version`)).ok; } catch { return false; } },
      { timeout: 10000, label: 'CDP' });

    cdp = await openPage(debugPort, `http://127.0.0.1:${port}/control?op=${TOKEN}`);
    await waitFor(async () => (await text(cdp, '#role')) === 'operator', { timeout: 15000, label: 'operator role' });

    // 1. the banner and the availability pill ---------------------------------
    await waitFor(async () => (await text(cdp, '#sim-state')) === 'sim ready', { timeout: 10000, label: 'sim ready' });
    const banner = await text(cdp, '#sim-sec .sim-banner');
    check('the simulator banner is permanent and word for word',
      banner.trim() === 'SIMULATED EVENTS — nothing here comes from TikTok', JSON.stringify(banner.trim()));
    const starting = await cdp.eval(`({
      disabled: [...document.querySelectorAll('#sim-sec [data-control]')].filter((e) => e.disabled).length,
      total: document.querySelectorAll('#sim-sec [data-control]').length,
      note: document.getElementById('sim-stream').hidden
    })`);
    check('every simulator control is enabled against a real server',
      starting.disabled === 0 && starting.total > 12, JSON.stringify(starting));
    check('the sim-safe filter needs no note', starting.note === true);
    await cdp.shot('01-sim-ready.png');

    // 2. fill 8 --------------------------------------------------------------
    await typeInto(cdp, '#sim-count', '8');
    await choose(cdp, '#sim-team', 'any');
    await realClick(cdp, '#sim-fill');
    await waitFor(async () => (await count(cdp, '#sim-roster .sim-name')) === 8, { timeout: 8000, label: 'eight roster chips' });
    const ids = await cdp.eval(`[...document.querySelectorAll('#sim-roster .sim-name')].map((li) => ({
      id: li.title.replace(/^id: /, ''), name: li.querySelector('b').textContent,
      team: li.getAttribute('data-team') }))`);
    await waitFor(() => lastState && (lastState.viewers || []).filter((v) => String(v.id || '').startsWith('sim-')).length === 8,
      { timeout: 8000, label: 'eight sim viewers on the roster' });
    const seated = (lastState.viewers || []).filter((v) => String(v.id || '').startsWith('sim-'))
      .map((v) => ({ id: String(v.id), name: String(v.name), team: v.team === 1 ? 'B' : 'A' }))
      .sort((a, b) => a.id.localeCompare(b.id));
    const shown = ids.slice().sort((a, b) => a.id.localeCompare(b.id));
    check('fill 8 shows eight names and teams from the reply, matching the game roster',
      shown.length === 8 && shown.every((r, i) => r.id === seated[i].id && r.name === seated[i].name && r.team === seated[i].team),
      JSON.stringify({ shown, seated }));
    const teams = new Set(shown.map((r) => r.team));
    check('team "any" splits the fill across both teams', teams.has('A') && teams.has('B'), JSON.stringify([...teams]));
    await waitFor(async () => /fake viewers 8/.test(await text(cdp, '#sim-viewers')), { timeout: 6000, label: 'fake viewers 8' });
    check('the live fake-viewer count reads 8', /fake viewers 8/.test(await text(cdp, '#sim-viewers')),
      await text(cdp, '#sim-viewers'));
    check('the fill line names the count and team', /seated 8 viewers/.test(await text(cdp, '#sim-fill-note')) &&
      /team any/.test(await text(cdp, '#sim-fill-note')), await text(cdp, '#sim-fill-note'));
    await cdp.shot('02-filled.png');

    // a live gift from TikTok's side, for the mistake this chip prevents ------
    tikbox.send(envelope('gift', 'real-9001', {
      gift_id: 5655, gift_name: 'Rose', diamond_count: 1, repeat_count: 1, repeat_end: true,
    }));
    const liveRow = await waitRow(cdp, (r) => r.who === 'real-9001' || r.who === 'Display real-9001',
      'the live gift row');

    // 3. one simulated gift from a seated viewer ------------------------------
    const first = shown[0];
    // The bridge derives a viewer's id from the name it is handed, so a seated
    // viewer is addressed by the stem of its id ("sim-1" for "sim-sim-1").
    const firstActor = first.id.replace(/^sim-/, '');
    await choose(cdp, '#sim-action', 'gift');
    await typeInto(cdp, '#sim-user', first.name);
    await choose(cdp, '#sim-gift', '0');
    await realClick(cdp, '#sim-send');
    const giftRow = await waitRow(cdp, (r) => r.kind === 'gift' && r.sim === 'true' && r.who === firstActor,
      'simulated gift row');
    check('a simulated gift is badged SIM with its chip', giftRow && giftRow.chip === true,
      JSON.stringify(giftRow));
    check('a name already on the roster acts as that viewer, not a new one',
      giftRow.who === firstActor && (lastState.viewers || []).filter((v) => String(v.id || '').startsWith('sim-')).length === 8,
      JSON.stringify({ who: giftRow.who, simViewers: (lastState.viewers || []).filter((v) => String(v.id || '').startsWith('sim-')).length }));
    check('the simulated gift row reads as a gift of the chosen name',
      /Rose/.test(giftRow.detail), giftRow.detail);
    check('the live gift beside it carries no SIM chip',
      liveRow && liveRow.sim === null && liveRow.chip === false, JSON.stringify(liveRow));
    await cdp.shot('03-gift-sim-chip.png');

    // 4. chat from the controller --------------------------------------------
    // The intro runs first and nobody holds the tank until the round is aiming.
    await waitFor(() => (lastState.viewers || []).some((v) => v.up === true) && lastState.phase === 'AIMING',
      { timeout: 60000, interval: 200, label: 'a viewer on turn (AIMING)' });
    await sleep(400);
    await realClick(cdp, '[data-scenario="chat"]');
    const chatRow = await waitRow(cdp, (r) => r.kind === 'chat' && /a:45 p:70/.test(r.detail), 'controller chat row');
    check('a one-click chat goes out as the controller and lands in Activity',
      chatRow.sim === 'true' && chatRow.chip === true && chatRow.out === 'aim',
      JSON.stringify({ who: chatRow.who, out: chatRow.out }));
    await realClick(cdp, '[data-scenario="fire"]');
    const fireRow = await waitRow(cdp, (r) => r.kind === 'chat' && r.detail === 'fire', 'fire chat row');
    check('the fire scenario fires a shot for the controller (outcome "fire")', fireRow.out === 'fire' && fireRow.chip === true, fireRow.out);
    await cdp.shot('04-chat-fire.png');

    // a chat from someone who does not hold the tank is ignored, in the bridge's words
    const other = (lastState.viewers || []).find((v) => String(v.id || '').startsWith('sim-') && v.up !== true);
    const otherActor = String(other.id).replace(/^sim-/, '');
    await choose(cdp, '#sim-action', 'chat');
    await typeInto(cdp, '#sim-user', other.name);
    await typeInto(cdp, '#sim-text', 'a:10 p:20');
    await realClick(cdp, '#sim-send');
    const idleRow = await waitRow(cdp, (r) => r.kind === 'chat' && r.who === otherActor && /a:10 p:20/.test(r.detail),
      'non-controller chat row');
    check('a chat from a viewer who is not on turn is ignored, with the bridge\'s reason',
      /^ignored — /.test(idleRow.out) && idleRow.chip === true, JSON.stringify(idleRow));
    await choose(cdp, '#sim-action', 'gift');

    // 5. like 1000, Money Gun, Future Encounter ------------------------------
    await realClick(cdp, '[data-scenario="like"]');
    const likeRow = await waitRow(cdp, (r) => r.kind === 'like', 'like row');
    check('the like 1000 scenario lands badged SIM', likeRow.chip === true && /1000/.test(likeRow.detail),
      JSON.stringify({ detail: likeRow.detail, out: likeRow.out }));
    await realClick(cdp, '[data-scenario="moneygun"]');
    const gunRow = await waitRow(cdp, (r) => r.kind === 'gift' && /Money Gun/.test(r.detail), 'Money Gun row');
    check('Money Gun lands with its 500-coin price', /500 coins/.test(gunRow.detail) && gunRow.chip === true,
      gunRow.detail);
    await realClick(cdp, '[data-scenario="future"]');
    const futureRow = await waitRow(cdp, (r) => r.kind === 'gift' && /Future Encounter/.test(r.detail), 'Future Encounter row');
    check('Future Encounter lands with its 1500-coin price', /1500 coins/.test(futureRow.detail),
      futureRow.detail);

    // 6. clear ---------------------------------------------------------------
    await realClick(cdp, '#sim-clear');
    await waitFor(async () => /cleared \d+ simulated viewers/.test(await text(cdp, '#sim-reply')),
      { timeout: 6000, label: 'clear reply' });
    const cleared = await text(cdp, '#sim-reply');
    check('clear removes exactly the eight simulated viewers', /cleared 8 simulated viewers/.test(cleared), cleared);
    check('the roster list empties with it', (await count(cdp, '#sim-roster .sim-name')) === 0);
    await waitFor(async () => /fake viewers 0/.test(await text(cdp, '#sim-viewers')), { timeout: 6000, label: 'fake viewers 0' });
    check('the fake-viewer count returns to 0', /fake viewers 0/.test(await text(cdp, '#sim-viewers')));
    await cdp.shot('05-cleared.png');
    check('the live viewer was not touched by clear',
      (lastState.viewers || []).some((v) => String(v.id) === 'real-9001'),
      JSON.stringify((lastState.viewers || []).map((v) => v.id)));

    // 7. a bad count is the server's refusal to give -------------------------
    await typeInto(cdp, '#sim-count', '41');
    await realClick(cdp, '#sim-fill');
    await waitFor(async () => /fill refused/.test(await text(cdp, '#sim-reply')), { timeout: 6000, label: 'bad count reply' });
    const badCount = await text(cdp, '#sim-reply');
    check('a bad count shows the server\'s own reason', /fill refused — bad-field:count/.test(badCount), badCount);
    check('a refused fill seats nobody', (await count(cdp, '#sim-roster .sim-name')) === 0);
    await cdp.shot('06-bad-count.png');

    // 8. hide simulated ------------------------------------------------------
    await realClick(cdp, '[data-scenario="like"]');
    await waitRow(cdp, (r) => r.kind === 'like' && r.sim === 'true', 'a sim row before hiding');
    const beforeHide = await rowsNow(cdp);
    await realClick(cdp, '#diag-nosim');
    await waitFor(async () => !(await rowsNow(cdp)).some((r) => r.sim === 'true'), { timeout: 5000, label: 'sim rows hidden' });
    const afterHide = await rowsNow(cdp);
    check('hide simulated removes every SIM row from the tail',
      afterHide.every((r) => r.sim !== 'true') && afterHide.length < beforeHide.length,
      JSON.stringify({ before: beforeHide.length, after: afterHide.length }));
    check('hide simulated keeps the live event visible',
      afterHide.some((r) => r.who === 'real-9001' || r.who === 'Display real-9001'),
      JSON.stringify(afterHide.map((r) => r.who)));
    await cdp.shot('07-hide-simulated.png');
    await realClick(cdp, '#diag-nosim');
    await waitFor(async () => (await rowsNow(cdp)).some((r) => r.sim === 'true'), { timeout: 5000, label: 'sim rows back' });
    check('the toggle brings them back', (await rowsNow(cdp)).some((r) => r.sim === 'true'));

    // 9. history carries the same chip --------------------------------------
    await cdp.eval("document.getElementById('diag-hist-wrap').open = true");
    await cdp.eval("document.getElementById('diag-hist-form').requestSubmit()");
    await waitFor(async () => (await count(cdp, '#diag-hist .diag-row')) > 0, { timeout: 8000, label: 'history rows' });
    const hist = await cdp.eval(`[...document.querySelectorAll('#diag-hist .diag-row')].map((r) => ({
      sim: r.getAttribute('data-sim'), chip: !!r.querySelector('.simchip'), who: (r.querySelector('.who')||{}).textContent }))`);
    const histSim = hist.filter((h) => h.sim === 'true' && h.chip === true).length;
    const histLive = hist.filter((h) => h.sim === null && h.chip === false).length;
    check('persisted simulator rows carry the SIM chip in history', histSim > 0,
      JSON.stringify({ rows: hist.length, sim: histSim, live: histLive }));
    check('a persisted live row stays unbadged in history', histLive > 0,
      JSON.stringify({ rows: hist.length, sim: histSim, live: histLive }));

    // 10. a filter that is not sim-safe raises the note ----------------------
    await cdp.eval(`(() => { const el = document.getElementById('acct-id');
      el.value = 'row-x'; el.dispatchEvent(new Event('input', { bubbles: true })); return el.value; })()`);
    await realClick(cdp, '#acct-apply');
    await waitFor(async () => {
      const s = await cdp.eval("({ hidden: document.getElementById('sim-stream').hidden, t: document.getElementById('sim-stream').textContent })");
      return s.hidden === false && /not sim-safe|sim-safe filter/.test(s.t) ? s : false;
    }, { timeout: 8000, label: 'sim-stream note' });
    const note = await text(cdp, '#sim-stream');
    check('a non-sim-safe stream filter raises the panel note', /row-x/.test(note) && /sim-safe/.test(note), note);
    await cdp.eval(`(() => { const el = document.getElementById('acct-id');
      el.value = 'default'; el.dispatchEvent(new Event('input', { bubbles: true })); return el.value; })()`);
    await realClick(cdp, '#acct-apply');
    await waitFor(async () => (await cdp.eval("document.getElementById('sim-stream').hidden")) === true,
      { timeout: 8000, label: 'note cleared' });
    check('the safe filter takes the note away again', (await cdp.eval("document.getElementById('sim-stream').hidden")) === true);

    // 10b. 1-coin test pricing -----------------------------------------------
    const P = {
      sw: () => cdp.eval(`(() => { const e = document.getElementById('pricing-sw');
        return { checked: e.getAttribute('aria-checked'), word: e.textContent.trim().replace(/\\s+/g, ' '),
                 disabled: e.disabled, pending: e.getAttribute('data-pending'), role: e.getAttribute('role'),
                 inSim: !!e.closest('#sim-sec') }; })()`),
      shown: (id) => cdp.eval(`(() => { const e = document.getElementById(${JSON.stringify(id)});
        return !!e && !e.hidden && e.getBoundingClientRect().height > 0; })()`),
      logHas: (re) => cdp.eval(`[...document.querySelectorAll('#log li')].some((li) => new RegExp(${JSON.stringify(re)}).test(li.textContent))`),
      alertText: () => cdp.eval(`(() => { const a = document.getElementById('alert');
        return a.hidden ? '' : a.textContent.replace(/\\s+/g, ' ').trim(); })()`),
    };
    const NOTE = 'TEST PRICING — every gift banks 1 coin (real prices still trigger their effects)';
    const noteOf = (id) => cdp.eval(`(document.getElementById(${JSON.stringify(id)}).textContent || '').replace(/\\s+/g, ' ').trim()`);

    await waitFor(async () => (await P.sw()).checked === 'false' && !(await P.sw()).disabled,
      { timeout: 8000, label: 'pricing switch live and off' });
    const off0 = await P.sw();
    check('the pricing switch sits in the Simulator section as a switch labelled "1-coin test pricing"',
      off0.inSim && off0.role === 'switch' && /1-coin test pricing/.test(off0.word), JSON.stringify(off0));
    check('with normal pricing no amber note is on screen',
      !(await P.shown('pricing-flat')) && !(await P.shown('pricing-strip')) &&
      !/TEST PRICING/.test(await text(cdp, '#s-mode')));
    check('the page is not told flat1 when the frame says normal',
      !lastState || !lastState.pricing || lastState.pricing.mode === 'normal',
      JSON.stringify(lastState && lastState.pricing));

    await realClick(cdp, '#pricing-sw');
    await waitFor(async () => (await P.sw()).checked === 'true', { timeout: 8000, label: 'pricing flat1' });
    const on1 = await P.sw();
    check('toggling on: the server replies ok with mode flat1',
      await P.logHas('reply \\{"t":"pricing","ok":true,"mode":"flat1"\\}'));
    check('toggling on: the state frame carries pricing flat1 and the switch reflects it',
      on1.checked === 'true' && /●/.test(on1.word) &&
      (lastState && lastState.pricing && lastState.pricing.mode === 'flat1'),
      JSON.stringify({ on1, frame: lastState && lastState.pricing }));
    check('the amber note shows on the panel, word for word', (await P.shown('pricing-flat')) &&
      (await noteOf('pricing-flat')) === NOTE, await noteOf('pricing-flat'));
    check('the same note shows in the operator strip', (await P.shown('pricing-strip')) &&
      (await noteOf('pricing-strip')) === NOTE, await noteOf('pricing-strip'));
    const mode1 = await text(cdp, '#s-mode');
    check('the match-state strip carries the test-pricing flag', /TEST PRICING/.test(mode1) &&
      (await cdp.eval("document.getElementById('c-round').getAttribute('data-flat1')")) === 'true', mode1);
    const amber = await cdp.eval(`(() => { const n = getComputedStyle(document.getElementById('pricing-flat'));
      return { border: n.borderLeftColor, gold: getComputedStyle(document.documentElement).getPropertyValue('--gold').trim() }; })()`);
    check('the note uses the palette amber (--gold), no new colour', amber.border === 'rgb(255, 209, 92)' && /ffd15c/i.test(amber.gold), JSON.stringify(amber));
    await cdp.shot('10-flat1-on.png');

    // At 390 px with the note up: nothing scrolls sideways, the switch stays on screen.
    await cdp.send('Emulation.setDeviceMetricsOverride', { width: 390, height: 900, deviceScaleFactor: 1, mobile: true });
    await sleep(250);
    const narrowP = await cdp.eval(`(() => { const r = document.getElementById('pricing-sw').getBoundingClientRect();
      return { sw: document.scrollingElement.scrollWidth, cw: document.scrollingElement.clientWidth,
               left: Math.round(r.left), right: Math.round(r.right), h: Math.round(r.height) }; })()`);
    check('at 390 px with test pricing on there is no sideways scroll and the switch is a 44 px target',
      narrowP.sw <= narrowP.cw + 1 && narrowP.left >= 0 && narrowP.right <= 391 && narrowP.h >= 44, JSON.stringify(narrowP));
    await cdp.shot('11-flat1-390px.png');
    await cdp.send('Emulation.setDeviceMetricsOverride', { width: 1280, height: 1700, deviceScaleFactor: 1, mobile: false });
    await sleep(150);

    // A refusal: the console's own socket sends an invalid mode (the next pricing
    // frame is rewritten on its way out), the server refuses, and the switch stays
    // on the server's truth, which is still flat1.
    await cdp.eval(`(() => { const send = WebSocket.prototype.send; window.__realSend = send;
      WebSocket.prototype.send = function (d) {
        if (typeof d === 'string' && d.indexOf('"t":"pricing"') > -1) {
          WebSocket.prototype.send = send; d = JSON.stringify({ t: 'pricing', mode: 'bogus' }); window.__sentBad = d;
        }
        return send.call(this, d); }; return true; })()`);
    await realClick(cdp, '#pricing-sw');
    await waitFor(async () => /bad-field:mode/.test(await P.alertText()), { timeout: 8000, label: 'pricing refusal alert' });
    const bad = await P.alertText();
    check('the invalid mode really went out on the console\'s own socket',
      (await cdp.eval('window.__sentBad')) === '{"t":"pricing","mode":"bogus"}');
    check('a refusal surfaces the server\'s reason', /pricing refused/.test(bad) && /bad-field:mode/.test(bad), bad);
    await sleep(400);
    const afterBad = await P.sw();
    check('after the refusal the switch still shows the server\'s mode (flat1), not the click',
      afterBad.checked === 'true' && afterBad.pending === null && (await P.shown('pricing-flat')) &&
      (await P.shown('pricing-strip')), JSON.stringify(afterBad));
    await cdp.shot('12-pricing-refused.png');

    // Off again, from the keyboard: focus, Enter.
    await cdp.eval("document.getElementById('pricing-sw').focus(); true");
    check('the pricing switch is keyboard reachable (a button, enabled, takes focus)',
      (await cdp.eval("document.activeElement && document.activeElement.id")) === 'pricing-sw' &&
      (await cdp.eval("document.getElementById('pricing-sw').tabIndex")) >= 0);
    await cdp.send('Input.dispatchKeyEvent', { type: 'keyDown', key: 'Enter', code: 'Enter', text: '\r', windowsVirtualKeyCode: 13 });
    await cdp.send('Input.dispatchKeyEvent', { type: 'keyUp', key: 'Enter', code: 'Enter', windowsVirtualKeyCode: 13 });
    await waitFor(async () => (await P.sw()).checked === 'false', { timeout: 8000, label: 'pricing normal' });
    check('toggling off from the keyboard: reply ok mode normal, state normal',
      (await P.logHas('reply \\{"t":"pricing","ok":true,"mode":"normal"\\}')) &&
      lastState && lastState.pricing && lastState.pricing.mode === 'normal',
      JSON.stringify(lastState && lastState.pricing));
    check('toggling off clears the panel note, the strip line and the match-strip flag',
      !(await P.shown('pricing-flat')) && !(await P.shown('pricing-strip')) &&
      !/TEST PRICING/.test(await text(cdp, '#s-mode')) &&
      (await cdp.eval("document.getElementById('c-round').getAttribute('data-flat1')")) === 'false');
    await cdp.shot('13-flat1-off.png');

    // 11. keyboard reach -----------------------------------------------------
    const kb = await cdp.eval(`(() => {
      const el = document.getElementById('sim-fill'); el.focus();
      const focused = document.activeElement && document.activeElement.id;
      return { focused, tag: el.tagName, disabled: el.disabled };
    })()`);
    await cdp.send('Input.dispatchKeyEvent', { type: 'keyDown', key: 'Tab', code: 'Tab', windowsVirtualKeyCode: 9 });
    await cdp.send('Input.dispatchKeyEvent', { type: 'keyUp', key: 'Tab', code: 'Tab', windowsVirtualKeyCode: 9 });
    const afterTab = await cdp.eval("document.activeElement && (document.activeElement.id || document.activeElement.getAttribute('data-scenario') || document.activeElement.tagName)");
    check('simulator controls are keyboard reachable', kb.focused === 'sim-fill' && kb.disabled === false &&
      afterTab !== 'sim-fill', JSON.stringify({ kb, afterTab }));

    // 12. 390 px, no sideways scroll ----------------------------------------
    await cdp.send('Emulation.setDeviceMetricsOverride', { width: 390, height: 900, deviceScaleFactor: 1, mobile: true });
    await sleep(250);
    const narrow = await cdp.eval(`({
      sw: document.scrollingElement.scrollWidth, cw: document.scrollingElement.clientWidth,
      ctrl: document.getElementById('sim-fill').getBoundingClientRect().width,
      sim: !!document.getElementById('sim-sec')
    })`);
    check('at 390 px the page does not scroll sideways', narrow.sw <= narrow.cw + 1 && narrow.sim,
      JSON.stringify(narrow));
    await cdp.shot('08-390px.png');
    await cdp.send('Emulation.setDeviceMetricsOverride', { width: 1280, height: 1700, deviceScaleFactor: 1, mobile: false });
    await sleep(150);

    // 13. a dropped socket disables every control ---------------------------
    await stopGame(game); game = null;
    await waitFor(async () => (await text(cdp, '#conn')) === 'offline', { timeout: 12000, label: 'offline pill' });
    const dead = await cdp.eval(`({
      disabled: [...document.querySelectorAll('#sim-sec [data-control]')].filter((e) => e.disabled).length,
      total: document.querySelectorAll('#sim-sec [data-control]').length
    })`);
    check('with the socket down every simulator control is disabled',
      dead.total > 0 && dead.disabled === dead.total, JSON.stringify(dead));
    const deadP = await P.sw();
    check('with the socket down the pricing switch is disabled and still shows the last server mode (normal)',
      deadP.disabled === true && deadP.checked === 'false', JSON.stringify(deadP));
    await cdp.shot('09-offline.png');
  } finally {
    try { if (cdp) cdp.ws.close(); } catch {}
    try { if (chrome) chrome.kill('SIGKILL'); } catch {}
    try { if (bridge) bridge.close(); } catch {}
    try { if (tikbox) await tikbox.close(); } catch {}
    if (game) await stopGame(game);
  }

  const failed = CHECKS.filter((c) => !c.ok).length;
  console.log(`\n${CHECKS.length - failed}/${CHECKS.length} checks passed`);
  if (failed) process.exitCode = 1;
}
main().catch((e) => { console.error('ERROR', e); process.exit(2); });
"""


def main() -> int:
    out = Path(tempfile.mkdtemp(prefix="m26-sim-"))
    db = out / "tanktok.db"
    script = out / "m26_sim_ui.mjs"
    script.write_text(SCRIPT, encoding="utf-8")
    env = dict(os.environ, M26_REPO=str(REPO), M26_OUT=str(out), M26_DB=str(db))
    proc = subprocess.run(["node", str(script)], cwd=str(REPO), env=env)
    return proc.returncode


if __name__ == "__main__":
    sys.exit(main())
