#!/usr/bin/env python3
"""M24 acceptance test: the operator page's diagnostics panels, in real Chrome.

Run: timeout 300 python3 tests/m24_diag_ui.py < /dev/null

Phase A drives the real game server on a free port with a throwaway sqlite
diag history and a fake diag producer (a small script that authenticates as the
bridge and emits contract frames), so every panel is exercised end to end:

  1. the state frame seeds the panel and says ``live``;
  2. a gift row shows name, ``Rose ×3 · 90 coins`` and a plain outcome;
  3. an ignored chat row shows its reason;
  4. pause buffers, resume redraws with no gap;
  5. a kind chip and the text filter narrow the tail;
  6. likes at burst rate coalesce into one row and the UI says so;
  7. history renders a page of 200 and "load older" appends the rest;
  8. no-history (sqlite removed) shows its message;
  9. Export CSV carries the header and one row per event;
 10. copy on a row puts one JSON event on the clipboard;
 11. stream switch round-trips and a rejected id keeps the old selection;
 12. at 390 px wide the page does not scroll sideways;
 13. killing the server disables the server-backed controls.

Phase B loads the same page with a WebSocket that answers the state frame
*without* the diag keys: the panels must say ``server does not send diagnostics
yet`` instead of looking empty, and must switch to ``live`` when a later frame
carries the keys.

The browser plumbing (Chrome, CDP, the harness) lives in Node, so this wrapper
feeds the script to ``node`` and returns its exit code.  No third-party Python
packages.
"""
from __future__ import annotations

import json
import os
import sqlite3
import subprocess
import sys
import tempfile
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
REPO = HERE.parent

# Phase B only: a socket that answers auth and sends a state frame without the
# diag keys, then lets the test send one with them.
FAKE_WS = r"""
(function () {
  if (window.__diagFakeInstalled) { return; }
  window.__diagFakeInstalled = true;
  function toFrame(obj) {
    var bytes = [3].concat(Array.from(new TextEncoder().encode(JSON.stringify(obj))));
    return new Uint8Array(bytes).buffer;
  }
  function FakeWS(url) {
    var self = this;
    this.url = url; this.readyState = 0; this.binaryType = 'blob';
    this.onopen = this.onmessage = this.onclose = this.onerror = null;
    window.__fake = this;
    setTimeout(function () {
      if (self.readyState === 3) { return; }
      self.readyState = 1;
      if (self.onopen) { self.onopen({}); }
    }, 0);
  }
  FakeWS.CONNECTING = 0; FakeWS.OPEN = 1; FakeWS.CLOSING = 2; FakeWS.CLOSED = 3;
  FakeWS.prototype.send = function (raw) {
    var msg;
    try { msg = JSON.parse(raw); } catch (e) { return; }
    if (msg.t !== 'auth') { return; }
    this.emit({ ok: true, operator: true, session: { id: 's1', name: 'fake' } });
    this.state(false);
  };
  FakeWS.prototype.close = function () { this.readyState = 3; };
  FakeWS.prototype.emit = function (obj) {
    if (this.onmessage) { this.onmessage({ data: JSON.stringify(obj) }); }
  };
  FakeWS.prototype.state = function (withDiag) {
    var state = {
      phase: 'aim', round: 1, wins: [0, 0], mode: 'two', turn: 0,
      tanks: [], viewers: [], bots_on: false
    };
    if (withDiag) {
      state.diag = [{ id: 'b1', ts: Date.now(), kind: 'chat', stream: 'row-A',
        user: { id: 'u1', name: 'Later' }, detail: { text: 'keys arrived' },
        outcome: 'applied', reason: 'seated, +1 turn' }];
      state.diag_stream = { id: 'row-A', observed: [{ stream: 'row-A', lastTs: Date.now(), count: 1 }] };
    }
    if (this.onmessage) { this.onmessage({ data: toFrame(state) }); }
  };
  window.__emitState = function (withDiag) { if (window.__fake) { window.__fake.state(!!withDiag); } };
  Object.defineProperty(window, 'WebSocket', {
    value: FakeWS, configurable: true, writable: true
  });
})();
"""

SCRIPT = r"""
import assert from 'node:assert/strict';
import { spawn } from 'node:child_process';
import { mkdirSync, mkdtempSync, readdirSync, readFileSync, renameSync, writeFileSync } from 'node:fs';
import { join } from 'node:path';

const REPO = process.env.M24_REPO;
const OUT = process.env.M24_OUT;
const FAKE = process.env.M24_FAKE;
const DB = process.env.M24_DB;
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
  async open() { await new Promise((res, rej) => { this.ws.addEventListener('open', res, { once: true }); this.ws.addEventListener('error', rej, { once: true }); }); return this; }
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
  await waitFor(() => { try { return readFileSync(f, 'utf8').trim(); } catch { return false; } }, { timeout: 15000, interval: 50, label: 'DevToolsActivePort' });
  return Number(readFileSync(f, 'utf8').split('\n')[0]);
}
async function openPage(debugPort, url) {
  const target = await (await fetch(`http://127.0.0.1:${debugPort}/json/new?about:blank`, { method: 'PUT' })).json();
  const cdp = await new CDP(target.webSocketDebuggerUrl).open();
  await cdp.send('Page.enable'); await cdp.send('Runtime.enable');
  await cdp.send('Emulation.setDeviceMetricsOverride', { width: 1280, height: 1600, deviceScaleFactor: 1, mobile: false });
  if (url) {
    await cdp.send('Page.navigate', { url });
    await waitFor(async () => (await cdp.eval('document.readyState')) === 'complete', { timeout: 10000, interval: 50, label: 'load' });
  }
  return cdp;
}
const text = (cdp, sel) => cdp.eval(`(document.querySelector(${JSON.stringify(sel)}) || {}).textContent || ''`);
const count = (cdp, sel) => cdp.eval(`document.querySelectorAll(${JSON.stringify(sel)}).length`);

async function realClick(cdp, selector) {
  const box = await cdp.eval(`(() => { const el = document.querySelector(${JSON.stringify(selector)});
    if (!el) return null; el.scrollIntoView({ block: 'center', inline: 'center' });
    const r = el.getBoundingClientRect();
    return { x: r.left + r.width / 2, y: r.top + r.height / 2 }; })()`);
  if (!box) throw new Error('no element ' + selector);
  await cdp.send('Input.dispatchMouseEvent', { type: 'mousePressed', x: box.x, y: box.y, button: 'left', clickCount: 1 });
  await cdp.send('Input.dispatchMouseEvent', { type: 'mouseReleased', x: box.x, y: box.y, button: 'left', clickCount: 1 });
}

function csvFiles() { return readdirSync(OUT).filter((f) => f.endsWith('.csv')); }
async function waitCsv(before) {
  await waitFor(() => csvFiles().some((f) => !before.includes(f)), { timeout: 5000, interval: 50, label: 'csv download' });
  return join(OUT, csvFiles().filter((f) => !before.includes(f)).pop());
}

async function openBridge(port, token) {
  const ws = new WebSocket(`ws://127.0.0.1:${port}/game`);
  const api = { ws, role: null, onStream: null };
  ws.onmessage = (ev) => {
    let msg; try { msg = JSON.parse(ev.data); } catch { return; }
    if (msg.role) { api.role = msg.role; }
    if (msg.t === 'stream' && api.onStream) { api.onStream(msg); }
  };
  await new Promise((res, rej) => { ws.onopen = res; ws.onerror = rej; });
  ws.send(JSON.stringify({ t: 'auth', role: 'bridge', token }));
  await waitFor(() => api.role === 'bridge', { timeout: 5000, label: 'bridge auth' });
  api.emit = (ev) => ws.send(JSON.stringify({ t: 'diag', ev }));
  api.reply = (obj) => ws.send(JSON.stringify(obj));
  return api;
}

async function main() {
  const port = await freePort();
  const chromeDir = mkdtempSync(join(ROOT, 'm24-chrome-'));
  const TOKEN = 'm24-op-token';
  const BRIDGE = 'm24-bridge-token';
  let game = startGame(port, { mode: 'two', env: {
    TANKTOK_OPERATOR_TOKEN: TOKEN, TANKTOK_BRIDGE_TOKEN: BRIDGE, TANKTOK_DB: DB
  } });
  let chrome = null, cdp = null, cdpB = null, bridge = null;
  try {
    await waitPort(port);
    chrome = spawn('google-chrome', [
      '--headless=new', '--no-sandbox', '--disable-gpu', '--disable-dev-shm-usage',
      '--hide-scrollbars', '--no-first-run', '--no-default-browser-check',
      '--remote-allow-origins=*', '--remote-debugging-port=0',
      `--user-data-dir=${chromeDir}`, '--window-size=1280,1600', 'about:blank',
    ], { stdio: ['ignore', 'pipe', 'pipe'] });
    chrome.stdout.on('data', () => {}); chrome.stderr.on('data', () => {});
    const debugPort = await readPort(chromeDir);
    await waitFor(async () => { try { return (await fetch(`http://127.0.0.1:${debugPort}/json/version`)).ok; } catch { return false; } }, { timeout: 10000, label: 'CDP' });

    const ORIGIN = `http://127.0.0.1:${port}`;
    cdp = await openPage(debugPort, `${ORIGIN}/control?op=${TOKEN}`);
    await cdp.send('Browser.setDownloadBehavior', { behavior: 'allow', downloadPath: OUT, eventsEnabled: true })
      .catch(() => cdp.send('Page.setDownloadBehavior', { behavior: 'allow', downloadPath: OUT }));
    await cdp.send('Browser.grantPermissions', { origin: ORIGIN, permissions: ['clipboardReadWrite'] }).catch(() => {});
    await waitFor(async () => (await text(cdp, '#role')) === 'operator', { timeout: 15000, label: 'operator role' });
    await waitFor(async () => (await text(cdp, '#diag-note')) === 'live', { timeout: 10000, label: 'live note' });
    check('state frame is recognised as carrying diag', (await text(cdp, '#diag-note')) === 'live');
    check('empty tail says it has no events yet', /no events yet/.test(await text(cdp, '#diag-empty')));

    bridge = await openBridge(port, BRIDGE);
    bridge.onStream = (msg) => {
      if (msg.id === 'bad-stream') {
        bridge.reply({ t: 'stream', ok: false, id: msg.id, reason: 'no-such-stream' });
      } else {
        bridge.reply({ t: 'stream', ok: true, id: msg.id });
      }
    };

    // 2 + 3. gift and ignored chat rows through the real server
    const T = Date.now();
    bridge.emit({ id: 'g1', ts: T, kind: 'gift', stream: 'row-A',
      user: { id: 'u-rose', name: 'RoseFan' },
      detail: { gift: 'Rose', coins: 90, repeat: 3, diamonds: 90 },
      outcome: 'applied', reason: 'seated, +1 turn' });
    bridge.emit({ id: 'c1', ts: T + 1, kind: 'chat', stream: 'row-A',
      user: { id: 'u-bob', name: 'Bob' },
      detail: { text: 'do the thing' },
      outcome: 'ignored', reason: 'not their turn' });
    await waitFor(async () => (await count(cdp, '#diag-live .diag-row')) === 2, { timeout: 5000, label: 'two live rows' });
    await cdp.shot('01-live.png');
    const gift = await cdp.eval(`(() => {
      const row = [...document.querySelectorAll('#diag-live .diag-row')]
        .find((r) => r.querySelector('.who').textContent === 'RoseFan');
      if (!row) return null;
      return { detail: row.querySelector('.detail').textContent,
               out: row.querySelector('.out').textContent,
               title: row.title, kind: row.getAttribute('data-kind') };
    })()`);
    check('gift row: name, "Rose ×3 · 90 coins", plain outcome',
      gift && gift.detail === 'Rose ×3 · 90 coins · 90 diamonds' &&
      gift.out === 'seated, +1 turn' && gift.kind === 'gift' && /u-rose/.test(gift.title),
      JSON.stringify(gift));
    const chat = await cdp.eval(`(() => {
      const row = [...document.querySelectorAll('#diag-live .diag-row')]
        .find((r) => r.querySelector('.detail').textContent === 'do the thing');
      return row ? { out: row.querySelector('.out').textContent,
                     outcome: row.getAttribute('data-out') } : null;
    })()`);
    check('ignored chat row shows its reason',
      chat && chat.out === 'ignored — not their turn' && chat.outcome === 'ignored',
      JSON.stringify(chat));

    // 5. filters
    await cdp.eval("document.getElementById('diag-text').value = 'RoseFan'; document.getElementById('diag-text').dispatchEvent(new Event('input'))");
    await waitFor(async () => (await count(cdp, '#diag-live .diag-row')) === 1, { timeout: 3000, label: 'text filter' });
    check('text filter narrows to the matching user', (await count(cdp, '#diag-live .diag-row')) === 1);
    await cdp.eval("document.getElementById('diag-text').value = ''; document.getElementById('diag-text').dispatchEvent(new Event('input'))");
    const totalBefore = await count(cdp, '#diag-live .diag-row');
    const giftBefore = await count(cdp, '#diag-live .diag-row[data-kind="gift"]');
    await cdp.eval("document.querySelector('[data-diag-kind=\"gift\"]').click()");
    await waitFor(async () => (await count(cdp, '#diag-live .diag-row[data-kind="gift"]')) === 0, { timeout: 3000, label: 'kind filter' });
    check('kind chip hides every gift row', (await count(cdp, '#diag-live .diag-row')) === totalBefore - giftBefore,
      'gift rows ' + giftBefore + ' of ' + totalBefore);
    await cdp.eval("document.querySelector('[data-diag-kind=\"gift\"]').click()");

    // 4. pause / resume without gaps
    await cdp.eval("document.getElementById('diag-pause').click()");
    const pausedRows = await count(cdp, '#diag-live .diag-row');
    bridge.emit({ id: 'p1', ts: Date.now(), kind: 'chat', stream: 'row-A', user: { id: 'u-p', name: 'P' }, detail: { text: 'paused one' }, outcome: 'applied', reason: 'seated, +1 turn' });
    bridge.emit({ id: 'p2', ts: Date.now() + 1, kind: 'chat', stream: 'row-A', user: { id: 'u-p', name: 'P' }, detail: { text: 'paused two' }, outcome: 'applied', reason: 'seated, +1 turn' });
    await sleep(500);
    const stillPaused = await count(cdp, '#diag-live .diag-row');
    check('pause freezes the drawn tail and says it buffers',
      stillPaused === pausedRows && /buffering/.test(await text(cdp, '#diag-note')),
      'rows ' + pausedRows + ' -> ' + stillPaused + '; note ' + (await text(cdp, '#diag-note')));
    await cdp.eval("document.getElementById('diag-pause').click()");
    await waitFor(async () => (await count(cdp, '#diag-live .diag-row')) === pausedRows + 2, { timeout: 3000, label: 'resume' });
    check('resume redraws both buffered events with no gap',
      (await count(cdp, '#diag-live .diag-row')) === pausedRows + 2 &&
      await cdp.eval("[...document.querySelectorAll('#diag-live .detail')].some(e => e.textContent === 'paused two')"));

    // 6. like burst coalescing
    const LT = Date.now();
    for (let i = 0; i < 40; i++) {
      bridge.emit({ id: 'l' + i, ts: LT + i, kind: 'like', stream: 'row-A',
        user: { id: 'u-like', name: 'Liker' }, detail: { count: 10 },
        outcome: 'applied', reason: 'clock +2s' });
    }
    await waitFor(async () => (await cdp.eval("getComputedStyle(document.getElementById('diag-coalesce')).display")) !== 'none',
      { timeout: 3000, label: 'coalesce note' });
    const coalesced = await cdp.eval("[...document.querySelectorAll('#diag-live .diag-row .detail')].filter(e => /^\\+\\d+ likes$/.test(e.textContent)).length");
    check('burst likes fold into one "+N likes" row', coalesced === 1, 'coalesced rows=' + coalesced);
    check('UI says it is coalescing',
      /coalescing likes/.test(await text(cdp, '#diag-coalesce')) && /\/s/.test(await text(cdp, '#diag-coalesce')),
      await text(cdp, '#diag-coalesce'));

    // 7. history pages from the real sqlite file
    await cdp.eval("document.getElementById('diag-hist-wrap').open = true");
    await cdp.eval("document.getElementById('diag-hist-form').requestSubmit()");
    await waitFor(async () => (await count(cdp, '#diag-hist .diag-row')) === 200, { timeout: 5000, label: 'history page 1' });
    check('history renders a page of 200',
      (await count(cdp, '#diag-hist .diag-row')) === 200 && /page of 200/.test(await text(cdp, '#diag-hist-note')),
      await text(cdp, '#diag-hist-note'));
    check('"load older" is enabled when nextBefore is present',
      !(await cdp.eval("document.getElementById('diag-hist-older').disabled")));
    await cdp.eval("document.getElementById('diag-hist-older').click()");
    await waitFor(async () => (await count(cdp, '#diag-hist .diag-row')) === 250, { timeout: 5000, label: 'history page 2' });
    check('"load older" appends the older page', (await count(cdp, '#diag-hist .diag-row')) === 250,
      'rows=' + (await count(cdp, '#diag-hist .diag-row')));
    check('older is disabled once nextBefore is exhausted',
      await cdp.eval("document.getElementById('diag-hist-older').disabled"));
    await cdp.shot('02-history.png');

    // 8. no-history, with the sqlite file taken away
    renameSync(DB, DB + '.away');
    await cdp.eval("document.getElementById('diag-hist-form').requestSubmit()");
    await waitFor(async () => (await text(cdp, '#diag-hist-note')) === 'no history yet', { timeout: 5000, label: 'no-history' });
    check('no-history shows its own message', (await count(cdp, '#diag-hist .diag-row')) === 0,
      await text(cdp, '#diag-hist-note'));
    renameSync(DB + '.away', DB);

    // 9. CSV of the live tail
    await cdp.eval(`(() => {
      const t = document.getElementById('diag-text');
      t.value = ''; t.dispatchEvent(new Event('input'));
      document.querySelectorAll('[data-diag-kind]').forEach((b) => {
        if (b.getAttribute('aria-pressed') !== 'true') b.click();
      });
      const p = document.getElementById('diag-problems');
      if (p.getAttribute('aria-pressed') === 'true') p.click();
    })()`);
    await waitFor(async () => (await cdp.eval("getComputedStyle(document.getElementById('diag-coalesce')).display")) === 'none',
      { timeout: 5000, label: 'burst decayed before CSV' });
    const before = csvFiles();
    await cdp.eval("document.getElementById('diag-csv').click()");
    const csvPath = await waitCsv(before);
    const csvText = readFileSync(csvPath, 'utf8');
    const lines = csvText.split(/\r?\n/).filter((l) => l.length);
    const liveRows = await count(cdp, '#diag-live .diag-row');
    check('CSV header is the documented column set',
      lines[0] === 'ts_iso,kind,stream,user_id,user_name,detail,outcome,reason', lines[0]);
    check('CSV has one row per event (no coalescing in the file)', lines.length - 1 === liveRows,
      'csv rows=' + (lines.length - 1) + ' tail rows=' + liveRows);
    check('CSV carries the gift row fields',
      /"RoseFan"/.test(csvText) && /"applied","seated, \+1 turn"/.test(csvText) &&
      /"gift","row-A"/.test(csvText));

    // 10. copy one row as a single JSON line
    await cdp.send('Page.bringToFront');
    await realClick(cdp, '#diag-live .diag-row .copy');
    await sleep(400);
    const clip = await cdp.eval("navigator.clipboard.readText().catch(() => '')");
    let clipOk = false, clipDetail = '';
    try {
      const obj = JSON.parse(clip);
      clipOk = typeof obj.id === 'string' && 'kind' in obj && 'ts' in obj;
      clipDetail = 'id=' + obj.id;
    } catch (e) {
      clipDetail = 'clipboard=' + JSON.stringify(clip).slice(0, 120) +
        ' button=' + (await text(cdp, '#diag-live .diag-row .copy'));
    }
    check('row copy puts one JSON event on the clipboard', clipOk, clipDetail);

    // 11. stream switch round-trip and refusal
    await cdp.eval(`(() => {
      document.getElementById('acct-id').value = 'row-B';
      document.getElementById('acct-apply').click();
    })()`);
    await waitFor(async () => (await text(cdp, '#acct-active')) === 'filter: row-B', { timeout: 3000, label: 'switch row-B' });
    check('stream switch round-trips', /now reading row-B/.test(await text(cdp, '#acct-reply')),
      await text(cdp, '#acct-reply'));
    await cdp.eval(`(() => {
      document.getElementById('acct-id').value = 'bad-stream';
      document.getElementById('acct-apply').click();
    })()`);
    await waitFor(async () => /refused/.test(await text(cdp, '#acct-reply')), { timeout: 3000, label: 'refusal' });
    await sleep(600);   // let a few state frames arrive: the refusal must hold
    const kept = await cdp.eval("document.getElementById('acct-select').value");
    check('rejected id keeps the old selection and shows the reason',
      (await text(cdp, '#acct-active')) === 'filter: row-B' && kept === 'row-B' &&
      /no-such-stream/.test(await text(cdp, '#acct-reply')),
      'active=' + (await text(cdp, '#acct-active')) + ' select=' + kept + ' reply=' + (await text(cdp, '#acct-reply')));

    // 11b. position + live-tail behaviour (newest first, no yank, jump control)
    await cdp.send('Emulation.setDeviceMetricsOverride', { width: 1280, height: 900, deviceScaleFactor: 1, mobile: false });
    await cdp.eval('window.scrollTo(0, 0)');
    await sleep(300);
    const pos = await cdp.eval(`(() => {
      const r = (id) => document.getElementById(id).getBoundingClientRect();
      const q = (sel) => document.querySelector(sel).getBoundingClientRect();
      return { actTop: Math.round(r('diag-activity').top + scrollY), acctTop: Math.round(r('diag-account').top + scrollY),
               listTop: Math.round(r('diag-live').top + scrollY), listBottom: Math.round(r('diag-live').bottom + scrollY),
               playersTop: Math.round(q('#h-players').top + scrollY), rulesTop: Math.round(q('#h-rules').top + scrollY),
               flowTop: Math.round(q('#h-flow').top + scrollY), sw: document.documentElement.scrollWidth, iw: innerWidth };
    })()`);
    check('Activity starts within 900 px of the top at 1280 wide', pos.actTop < 900 - 100, JSON.stringify(pos));
    check('Activity feed list is fully on screen at 1280x900 (no scroll needed)', pos.listBottom <= 900, JSON.stringify(pos));
    check('Activity sits above Players, Rules and Flow', pos.actTop < pos.playersTop && pos.actTop < pos.rulesTop && pos.actTop < pos.flowTop, JSON.stringify(pos));
    check('TikTok account sits beside Activity (same row, in view)', Math.abs(pos.acctTop - pos.actTop) <= 4 && pos.acctTop < 900, JSON.stringify(pos));
    await cdp.shot('05-above-the-fold-1280x900.png');
    check('feed is labelled newest-first in the UI', /newest first/i.test(await text(cdp, '#diag-order')), await text(cdp, '#diag-order'));

    const TB = Date.now() + 100000;
    for (let i = 0; i < 40; i++) {
      bridge.emit({ id: 'n' + i, ts: TB + i, kind: 'chat', stream: 'row-B', user: { id: 'u-n', name: 'Nora' },
        detail: { text: 'tail ' + i }, outcome: 'applied', reason: 'seated, +1 turn' });
    }
    await waitFor(async () => (await cdp.eval("document.querySelector('#diag-live .diag-row .detail') && document.querySelector('#diag-live .diag-row .detail').textContent")) === 'tail 39', { timeout: 5000, label: 'newest row on top' });
    check('newest event is the top row of the feed', true);
    const topNow = await cdp.eval("(() => { const l = document.getElementById('diag-live'); return { top: l.scrollTop, scrollable: l.scrollHeight > l.clientHeight, jumpHidden: document.getElementById('diag-jump').hidden }; })()");
    check('at the top the feed follows live and offers no jump control', topNow.scrollable && topNow.top === 0 && topNow.jumpHidden === true, JSON.stringify(topNow));
    await cdp.eval("(() => { const l = document.getElementById('diag-live'); l.scrollTop = 200; l.dispatchEvent(new Event('scroll')); })()");
    await sleep(100);
    const anchorBefore = await cdp.eval("document.querySelectorAll('#diag-live .diag-row')[10].getBoundingClientRect().top - document.getElementById('diag-live').getBoundingClientRect().top");
    const idBefore = await cdp.eval("document.querySelectorAll('#diag-live .diag-row')[10].querySelector('.detail').textContent");
    for (let i = 40; i < 43; i++) {
      bridge.emit({ id: 'n' + i, ts: TB + i, kind: 'chat', stream: 'row-B', user: { id: 'u-n', name: 'Nora' },
        detail: { text: 'tail ' + i }, outcome: 'applied', reason: 'seated, +1 turn' });
    }
    await waitFor(async () => (await cdp.eval("document.querySelector('#diag-live .diag-row .detail').textContent")) === 'tail 42', { timeout: 5000, label: 'new rows arrive while scrolled' });
    const away = await cdp.eval(`(() => { const l = document.getElementById('diag-live');
      const rows = l.querySelectorAll('.diag-row'); let hit = null;
      rows.forEach((r) => { if (r.querySelector('.detail').textContent === ${JSON.stringify('__X__')}) hit = r; });
      return { top: l.scrollTop, jumpHidden: document.getElementById('diag-jump').hidden, jump: document.getElementById('diag-jump').textContent }; })()`);
    const anchorAfter = await cdp.eval(`(() => { const l = document.getElementById('diag-live');
      const r = [...l.querySelectorAll('.diag-row')].find((x) => x.querySelector('.detail').textContent === ${JSON.stringify(idBefore)});
      return r.getBoundingClientRect().top - l.getBoundingClientRect().top; })()`);
    check('scrolled away: new rows do not yank the reader (same row stays put)', away.top > 0 && Math.abs(anchorAfter - anchorBefore) <= 2, JSON.stringify({ away, anchorBefore, anchorAfter }));
    check('scrolled away: "jump to newest" appears with a count', away.jumpHidden === false && /3 new/.test(away.jump), JSON.stringify(away));
    await cdp.eval("document.getElementById('diag-jump').click()");
    await sleep(150);
    const back = await cdp.eval("({ top: document.getElementById('diag-live').scrollTop, jumpHidden: document.getElementById('diag-jump').hidden })");
    check('jump to newest returns to the top and hides the control', back.top === 0 && back.jumpHidden === true, JSON.stringify(back));
    await cdp.send('Emulation.setDeviceMetricsOverride', { width: 1280, height: 1600, deviceScaleFactor: 1, mobile: false });

    // 12. 390 px: no sideways scroll
    await cdp.send('Emulation.setDeviceMetricsOverride', { width: 390, height: 900, deviceScaleFactor: 2, mobile: true });
    await sleep(300);
    const widths = await cdp.eval("({ sw: document.documentElement.scrollWidth, iw: window.innerWidth })");
    const fits = await cdp.eval(`(() => { const w = window.innerWidth + 1;
      const els = [...document.querySelectorAll('#diag-activity, #diag-account, #diag-live .diag-row, #acct-streams .stream-row')];
      return els.every((el) => el.getBoundingClientRect().right <= w); })()`);
    check('390 px wide: page does not scroll sideways', widths.sw <= widths.iw + 1, JSON.stringify(widths));
    check('390 px wide: every diag row stays inside the viewport', fits === true);
    await cdp.eval("document.getElementById('diag-activity').scrollIntoView()");
    await sleep(200);
    await cdp.shot('03-narrow.png');
    await cdp.send('Emulation.setDeviceMetricsOverride', { width: 1280, height: 1600, deviceScaleFactor: 1, mobile: false });

    // ---- B. a server that does not send the diag keys ---------------------
    cdpB = await openPage(debugPort, null);
    await cdpB.send('Page.addScriptToEvaluateOnNewDocument', { source: FAKE });
    await cdpB.send('Page.navigate', { url: `${ORIGIN}/control?op=${TOKEN}` });
    await waitFor(async () => (await cdpB.eval('document.readyState')) === 'complete', { timeout: 10000, label: 'load (B)' });
    await waitFor(async () => (await text(cdpB, '#role')) === 'operator', { timeout: 15000, label: 'operator role (B)' });
    await waitFor(async () => (await text(cdpB, '#diag-note')) === 'server does not send diagnostics yet',
      { timeout: 10000, label: 'degrade note' });
    await cdpB.shot('04-degrade.png');
    check('a state frame without diag keys says "server does not send diagnostics yet"',
      (await text(cdpB, '#diag-note')) === 'server does not send diagnostics yet' &&
      /server does not send diagnostics yet/.test(await text(cdpB, '#acct-streams')),
      await text(cdpB, '#diag-note'));
    await cdpB.eval("__emitState(true)");
    await waitFor(async () => (await text(cdpB, '#diag-note')) === 'live', { timeout: 3000, label: 'keys later honoured' });
    check('a later frame with the keys flips the panel to live',
      (await count(cdpB, '#diag-live .diag-row')) === 1);

    // 13. kill the server: the socket drops and its controls disable
    await stopGame(game);
    game = null;
    await waitFor(async () => (await cdp.eval("document.body.getAttribute('data-link')")) === 'down',
      { timeout: 5000, label: 'link down' });
    const disabled = await cdp.eval(`({
      apply: document.getElementById('acct-apply').disabled,
      search: document.getElementById('diag-hist-search').disabled,
      older: document.getElementById('diag-hist-older').disabled
    })`);
    check('server gone: stream switch and history controls are disabled',
      disabled.apply && disabled.search && disabled.older, JSON.stringify(disabled));
  } finally {
    try { if (bridge) bridge.ws.close(); } catch {}
    try { if (cdp) cdp.ws.close(); } catch {}
    try { if (cdpB) cdpB.ws.close(); } catch {}
    try { if (chrome) chrome.kill('SIGKILL'); } catch {}
    if (game) await stopGame(game);
  }

  const failed = CHECKS.filter((c) => !c.ok).length;
  console.log(`\n${CHECKS.length - failed}/${CHECKS.length} checks passed`);
  if (failed) process.exitCode = 1;
}
main().catch((e) => { console.error('ERROR', e); process.exit(2); });
"""


def build_db(path: Path) -> None:
    """The bridge's diag table, with 250 events for the paging check."""
    con = sqlite3.connect(path)
    con.execute("DROP TABLE IF EXISTS events")
    con.execute(
        "CREATE TABLE events (id TEXT PRIMARY KEY, ts INTEGER NOT NULL, kind TEXT,"
        " stream TEXT, user_id TEXT, user_name TEXT, detail TEXT, outcome TEXT, reason TEXT)"
    )
    now = int(time.time() * 1000)
    rows = []
    for i in range(1, 251):
        mod = i % 5
        kind = ["chat", "like", "gift", "follow", "chat"][mod]
        if mod in (0, 4):
            detail = {"text": f"history line {i}"}
        elif mod == 1:
            detail = {"count": 3}
        elif mod == 2:
            detail = {"gift": "Rose", "coins": 10, "repeat": 1, "diamonds": 10}
        else:
            detail = {}
        rows.append((
            f"h{i}", now - (251 - i) * 1000, kind,
            "row-B" if i % 3 == 0 else "row-A",
            f"u{i % 9}", f"User {i % 9}", json.dumps(detail),
            "ignored" if i % 7 == 0 else "applied",
            "not their turn" if i % 7 == 0 else "seated, +1 turn",
        ))
    con.executemany("INSERT INTO events VALUES (?,?,?,?,?,?,?,?,?)", rows)
    con.commit()
    con.close()


def main() -> int:
    out = Path(tempfile.mkdtemp(prefix="m24-diag-"))
    db = out / "tanktok.db"
    build_db(db)
    script = out / "m24_diag_ui.mjs"
    script.write_text(SCRIPT, encoding="utf-8")
    env = dict(os.environ, M24_REPO=str(REPO), M24_OUT=str(out),
               M24_FAKE=FAKE_WS, M24_DB=str(db))
    proc = subprocess.run(["node", str(script)], cwd=str(REPO), env=env)
    return proc.returncode


if __name__ == "__main__":
    sys.exit(main())
