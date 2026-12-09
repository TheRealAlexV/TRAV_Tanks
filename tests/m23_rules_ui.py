#!/usr/bin/env python3
"""M23 acceptance test: the operator page's rules editor, driven in real Chrome.

Run: timeout 180 python3 tests/m23_rules_ui.py < /dev/null

Starts the real game server on a free port with a throwaway rules file, loads
``/control?op=<token>`` in headless Chrome over the DevTools protocol, and
checks the rules section against the server's own 0x03 frames:

  1. the page authenticates as operator and draws the server's default list;
  2. adding a line marks the section dirty, and Save puts it into the next
     0x03 frame and the persisted rules file;
  3. a 121-character line is refused locally with a visible reason, and the
     server list is left unchanged;
  4. deleting the line and saving takes it out of the next 0x03 frame;
  5. a reload serves the persisted list back;
  6. dropping the socket disables every rules control.

The browser plumbing (Chrome, CDP, the harness) lives in Node, so this wrapper
feeds the script to ``node`` and returns its exit code.  No third-party Python
packages.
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
import { mkdtempSync, mkdirSync, readFileSync, writeFileSync } from 'node:fs';
import { join } from 'node:path';

const REPO = process.env.M23_REPO;
const OUT = process.env.M23_OUT;
const { GAME_DIR, ROOT, sleep, waitFor, freePort, waitPort, startGame, stopGame } =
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
    if (out.exceptionDetails) throw new Error(out.exceptionDetails.text + ' :: ' + expression);
    return out.result?.value;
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
  await cdp.send('Emulation.setDeviceMetricsOverride', { width: 1280, height: 1400, deviceScaleFactor: 1, mobile: false });
  await cdp.send('Page.navigate', { url });
  await waitFor(async () => (await cdp.eval('document.readyState')) === 'complete', { timeout: 10000, interval: 50, label: 'load' });
  return cdp;
}
const vals = (cdp) => cdp.eval("[...document.querySelectorAll('#rules-list input')].map(i=>i.value)");
const text = (cdp, sel) => cdp.eval(`document.querySelector(${JSON.stringify(sel)}).textContent`);

async function main() {
  const port = await freePort();
  const rulesFile = join(OUT, 'rules.json');
  const chromeDir = mkdtempSync(join(ROOT, 'm23-chrome-'));
  const TOKEN = 'm23-op-token';
  const game = startGame(port, { mode: 'two', env: { TANKTOK_OPERATOR_TOKEN: TOKEN, TANKTOK_RULES_FILE: rulesFile } });
  let chrome = null, cdp = null;
  try {
    await waitPort(port);
    const states = [];
    const obs = new WebSocket(`ws://127.0.0.1:${port}/game`);
    obs.binaryType = 'arraybuffer';
    obs.addEventListener('message', (ev) => {
      if (typeof ev.data === 'string') return;
      const b = Buffer.from(ev.data);
      if (b[0] === 0x03) { try { states.push(JSON.parse(b.subarray(1).toString('utf8'))); } catch {} }
    });
    await new Promise((res, rej) => { obs.addEventListener('open', res, { once: true }); obs.addEventListener('error', rej, { once: true }); });
    const latestRules = () => { for (let i = states.length - 1; i >= 0; i--) if (Array.isArray(states[i].rules)) return states[i].rules; return null; };
    await waitFor(() => latestRules() !== null, { timeout: 10000, label: 'observer first rules frame' });

    chrome = spawn('google-chrome', [
      '--headless=new', '--no-sandbox', '--disable-gpu', '--disable-dev-shm-usage',
      '--hide-scrollbars', '--no-first-run', '--no-default-browser-check',
      '--remote-allow-origins=*', '--remote-debugging-port=0',
      `--user-data-dir=${chromeDir}`, '--window-size=1280,1400', 'about:blank',
    ], { stdio: ['ignore', 'pipe', 'pipe'] });
    chrome.stdout.on('data', () => {}); chrome.stderr.on('data', () => {});
    const debugPort = await readPort(chromeDir);
    await waitFor(async () => { try { return (await fetch(`http://127.0.0.1:${debugPort}/json/version`)).ok; } catch { return false; } }, { timeout: 10000, label: 'CDP' });

    const URL = `http://127.0.0.1:${port}/control?op=${TOKEN}`;
    cdp = await openPage(debugPort, URL);
    await waitFor(async () => (await cdp.eval("document.getElementById('role').textContent")) === 'operator', { timeout: 15000, label: 'operator role' });
    await waitFor(async () => (await cdp.eval("document.querySelectorAll('#rules-list input').length")) === 10, { timeout: 15000, label: '10 default rules drawn' });
    check('page is operator and draws the 10 default rules', true, 'count=' + (await text(cdp, '#rules-count')));
    const base = await vals(cdp);
    check('rules list matches server default order', JSON.stringify(base) === JSON.stringify(latestRules()));

    await cdp.eval("document.getElementById('rules-add').click()");
    await waitFor(async () => (await cdp.eval("document.querySelectorAll('#rules-list input').length")) === 11, { timeout: 5000, label: 'row added' });
    await cdp.eval("document.querySelectorAll('#rules-list input')[10].focus()");
    await cdp.send('Input.insertText', { text: 'M23-ALPHA' });
    check('unsaved marker appears when the text differs', await cdp.eval("!document.getElementById('rules-dirty').hidden"));
    await cdp.shot('01-dirty.png');
    await cdp.eval("document.getElementById('rules-save').click()");
    await waitFor(async () => (await text(cdp, '#rules-status')) === 'saved', { timeout: 5000, label: 'saved' });
    await waitFor(() => { const r = latestRules(); return r && r.includes('M23-ALPHA'); }, { timeout: 5000, label: '0x03 carries new rule' });
    check('add + save: next 0x03 frame contains the new rule', latestRules().includes('M23-ALPHA'));
    check('dirty marker clears only after a successful save', await cdp.eval("document.getElementById('rules-dirty').hidden"));
    check('persisted file contains the new rule', JSON.parse(readFileSync(rulesFile, 'utf8')).rules.includes('M23-ALPHA'));

    const before = latestRules().slice();
    await cdp.eval("document.getElementById('rules-add').click()");
    await waitFor(async () => (await cdp.eval("document.querySelectorAll('#rules-list input').length")) === 12, { timeout: 5000, label: 'row added' });
    await cdp.eval("document.querySelectorAll('#rules-list input')[11].focus()");
    await cdp.send('Input.insertText', { text: 'x'.repeat(121) });
    const alertText = await text(cdp, '#rules-alert');
    check('121-char entry shows a visible local refusal',
      await cdp.eval("!document.getElementById('rules-alert').hidden") && /121 characters/.test(alertText), alertText);
    await cdp.shot('02-overlimit.png');
    await cdp.eval("document.getElementById('rules-save').click()");
    await sleep(600);
    check('refused save leaves the server list unchanged', JSON.stringify(latestRules()) === JSON.stringify(before));
    await cdp.eval("document.querySelectorAll('#rules-list .rrow')[11].querySelectorAll('button')[2].click()");

    const idx = (await vals(cdp)).indexOf('M23-ALPHA');
    await cdp.eval(`document.querySelectorAll('#rules-list .rrow')[${idx}].querySelectorAll('button')[2].click()`);
    await cdp.eval("document.getElementById('rules-save').click()");
    await waitFor(() => { const r = latestRules(); return r && !r.includes('M23-ALPHA'); }, { timeout: 5000, label: '0x03 drops rule' });
    check('delete + save: next 0x03 frame no longer contains the rule', !latestRules().includes('M23-ALPHA'));

    await cdp.eval("document.getElementById('rules-add').click()");
    await cdp.eval(`document.querySelectorAll('#rules-list input')[${(await vals(cdp)).length - 1}].focus()`);
    await cdp.send('Input.insertText', { text: 'M23-PERSIST' });
    await cdp.eval("document.getElementById('rules-save').click()");
    await waitFor(async () => (await text(cdp, '#rules-status')) === 'saved', { timeout: 5000, label: 'saved marker' });
    await waitFor(() => { const r = latestRules(); return r && r.includes('M23-PERSIST'); }, { timeout: 5000, label: '0x03 carries marker' });
    await cdp.send('Page.navigate', { url: URL });
    await waitFor(async () => (await cdp.eval("document.getElementById('role').textContent")) === 'operator', { timeout: 15000, label: 'operator after reload' });
    await waitFor(async () => (await cdp.eval("document.querySelectorAll('#rules-list input').length")) > 0, { timeout: 10000, label: 'rules after reload' });
    check('reload brings the persisted list back', (await vals(cdp)).includes('M23-PERSIST'), 'count=' + (await text(cdp, '#rules-count')));
    check('section states the limits and the pane it drives',
      /120 characters/.test(await text(cdp, '#rules-note')) && /mRules/.test(await text(cdp, '#rules-note')));
    await cdp.shot('03-reloaded.png');

    obs.close();
    await stopGame(game);
    await waitFor(async () => (await cdp.eval("document.querySelector('#rules-list input') ? document.querySelector('#rules-list input').disabled : document.getElementById('rules-save').disabled")) === true, { timeout: 15000, interval: 100, label: 'controls disabled on drop' });
    check('all rules controls disable when the socket drops', await cdp.eval("[...document.querySelectorAll('#rules-sec [data-control]')].every(e => e.disabled)"));

    const failed = CHECKS.filter((c) => !c.ok);
    console.log(`\n${CHECKS.length - failed.length}/${CHECKS.length} checks passed`);
    process.exitCode = failed.length ? 1 : 0;
  } finally {
    try { chrome && chrome.kill('SIGKILL'); } catch {}
    try { if (game.game.exitCode === null) await stopGame(game); } catch {}
  }
}
main().catch((e) => { console.error('ERROR', e); process.exit(2); });
"""


def main() -> int:
    out = Path(tempfile.mkdtemp(prefix="m23-rules-"))
    script = out / "m23_rules_ui.mjs"
    script.write_text(SCRIPT, encoding="utf-8")
    env = dict(os.environ, M23_REPO=str(REPO), M23_OUT=str(out))
    proc = subprocess.run(["node", str(script)], cwd=str(REPO), env=env)
    return proc.returncode


if __name__ == "__main__":
    sys.exit(main())
