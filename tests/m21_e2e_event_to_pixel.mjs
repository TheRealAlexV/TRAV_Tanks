// M21: one scripted TikBox event goes in, a rendered change comes out.
//
//   node tests/m21_e2e_event_to_pixel.mjs
//
// The chain uses the real components on throwaway ports: the real bridge
// process, the real game server, and headless Chrome against the real field
// and /m/notice.html.  A fake TikBox socket is only the input transport.
//
//   1. a gift envelope seats a new viewer and grants a turn
//   2. a chat aim/power (45 / 70) followed by chat "fire" resolves a shot
//   3. the field and the notice pane are captured at that moment
//   4. the PNGs are decoded here, so "painted pixels" is measured, not assumed
//
// Artifacts: tests/artifacts/m21_shot_field.png and m21_shot_notice.png.

import assert from 'node:assert/strict';
import { spawn } from 'node:child_process';
import { mkdtempSync, mkdirSync, readFileSync, rmSync, statSync, writeFileSync } from 'node:fs';
import { join } from 'node:path';
import { inflateSync } from 'node:zlib';

import {
  STREAM,
  GAME_DIR,
  ROOT,
  sleep,
  waitFor,
  freePort,
  waitPort,
  startFakeTikBox,
  envelope,
} from '../bridge/tests/harness.mjs';

const HERE = new URL('.', import.meta.url).pathname;
const REPO = new URL('..', import.meta.url).pathname;
const ARTIFACTS = join(HERE, 'artifacts');
const BRIDGE_TOKEN = 'm21-test-bridge-token';
const CHECKS = [];

function check(name, condition, detail = '') {
  assert.ok(condition, `${name} failed${detail ? `: ${detail}` : ''}`);
  CHECKS.push(name);
  console.log(`  PASS  ${name}`);
}

function waitLog(buf, needle, timeout = 15000) {
  return waitFor(() => buf.text.includes(needle), { timeout, label: `bridge log ${needle}` });
}

// -- PNG pixel counting -----------------------------------------------------
// Chrome emits 8-bit, non-interlaced RGB or RGBA.  Decode enough to count
// pixels that actually carry ink instead of trusting file size.
function decodePngBuffer(buf) {
  assert.deepEqual([...buf.subarray(0, 8)], [137, 80, 78, 71, 13, 10, 26, 10], 'PNG signature');
  let off = 8;
  let ihdr = null;
  const idat = [];
  while (off + 8 <= buf.length) {
    const len = buf.readUInt32BE(off);
    const type = buf.toString('ascii', off + 4, off + 8);
    const data = buf.subarray(off + 8, off + 8 + len);
    off += 12 + len;
    if (type === 'IHDR') {
      ihdr = {
        width: data.readUInt32BE(0),
        height: data.readUInt32BE(4),
        depth: data[8],
        color: data[9],
        interlace: data[12],
      };
    } else if (type === 'IDAT') {
      idat.push(data);
    } else if (type === 'IEND') {
      break;
    }
  }
  assert.ok(ihdr, 'PNG has IHDR');
  assert.equal(ihdr.depth, 8, 'PNG is 8-bit');
  assert.equal(ihdr.interlace, 0, 'PNG is not interlaced');
  const bpp = ihdr.color === 6 ? 4 : ihdr.color === 2 ? 3 : 0;
  assert.ok(bpp, `PNG colour type ${ihdr.color} is RGB/RGBA`);
  const raw = inflateSync(Buffer.concat(idat));
  const stride = ihdr.width * bpp;
  const out = Buffer.alloc(stride * ihdr.height);
  let prev = Buffer.alloc(stride);
  for (let y = 0; y < ihdr.height; y += 1) {
    const filter = raw[y * (stride + 1)];
    const row = raw.subarray(y * (stride + 1) + 1, (y + 1) * (stride + 1));
    const cur = Buffer.alloc(stride);
    for (let x = 0; x < stride; x += 1) {
      const a = x >= bpp ? cur[x - bpp] : 0;
      const b = prev[x];
      const c = x >= bpp ? prev[x - bpp] : 0;
      let v = row[x];
      if (filter === 1) v += a;
      else if (filter === 2) v += b;
      else if (filter === 3) v += (a + b) >> 1;
      else if (filter === 4) {
        const p = a + b - c;
        const pa = Math.abs(p - a), pb = Math.abs(p - b), pc = Math.abs(p - c);
        v += pa <= pb && pa <= pc ? a : pb <= pc ? b : c;
      } else if (filter !== 0) {
        throw new Error(`PNG filter ${filter}`);
      }
      cur[x] = v & 0xff;
    }
    cur.copy(out, y * stride);
    prev = cur;
  }
  let alpha = 0, nonBlack = 0;
  const colors = new Set();
  for (let i = 0; i < out.length; i += bpp) {
    const r = out[i], g = out[i + 1], b = out[i + 2];
    const a = bpp === 4 ? out[i + 3] : 255;
    if (a > 0) alpha += 1;
    if (a > 0 && (r || g || b)) nonBlack += 1;
    if (a > 0 && colors.size < 4096) colors.add((r << 16) | (g << 8) | b);
  }
  return { ...ihdr, alpha, nonBlack, colors: colors.size };
}

function decodePng(path) {
  return decodePngBuffer(readFileSync(path));
}

// -- minimal CDP client over Node's built-in WebSocket ----------------------
class CDP {
  constructor(url) {
    this.ws = new WebSocket(url);
    this.nextId = 0;
    this.pending = new Map();
    this.handlers = new Map();
    this.ws.addEventListener('message', (ev) => {
      const msg = JSON.parse(ev.data);
      if (msg.id && this.pending.has(msg.id)) {
        const { resolve, reject, timer } = this.pending.get(msg.id);
        this.pending.delete(msg.id);
        clearTimeout(timer);
        if (msg.error) reject(new Error(`${msg.error.message} (${msg.error.code})`));
        else resolve(msg.result);
      } else if (!msg.id && msg.method) {
        for (const fn of this.handlers.get(msg.method) || []) {
          try { fn(msg.params); } catch { /* one listener must not kill the socket */ }
        }
      }
    });
  }

  on(method, fn) {
    if (!this.handlers.has(method)) this.handlers.set(method, []);
    this.handlers.get(method).push(fn);
  }

  async open() {
    await new Promise((resolve, reject) => {
      this.ws.addEventListener('open', resolve, { once: true });
      this.ws.addEventListener('error', () => reject(new Error('CDP socket error')), { once: true });
    });
    return this;
  }

  send(method, params = {}, timeout = 15000) {
    const id = ++this.nextId;
    this.ws.send(JSON.stringify({ id, method, params }));
    return new Promise((resolve, reject) => {
      const timer = setTimeout(() => {
        this.pending.delete(id);
        reject(new Error(`CDP timeout: ${method}`));
      }, timeout);
      this.pending.set(id, { resolve, reject, timer });
    });
  }

  async eval(expression) {
    const out = await this.send('Runtime.evaluate', {
      expression, returnByValue: true, awaitPromise: true,
    });
    if (out.exceptionDetails) throw new Error(out.exceptionDetails.text);
    return out.result?.value;
  }

  async capture(path) {
    const shot = await this.send('Page.captureScreenshot', {
      format: 'png', fromSurface: true, captureBeyondViewport: false, omitBackground: true,
    });
    writeFileSync(path, Buffer.from(shot.data, 'base64'));
    return decodePng(path);
  }
}

async function readDevtoolsPort(userDir, timeout = 15000) {
  const file = join(userDir, 'DevToolsActivePort');
  await waitFor(() => {
    try { return readFileSync(file, 'utf8').trim(); } catch { return false; }
  }, { timeout, interval: 50, label: 'Chrome DevToolsActivePort' });
  return Number(readFileSync(file, 'utf8').split('\n')[0]);
}

async function newPage(debugPort, url, width, height, { transparent = false } = {}) {
  const target = await (await fetch(`http://127.0.0.1:${debugPort}/json/new?about:blank`, {
    method: 'PUT',
  })).json();
  const cdp = await new CDP(target.webSocketDebuggerUrl).open();
  await cdp.send('Page.enable');
  await cdp.send('Runtime.enable');
  await cdp.send('Emulation.setDeviceMetricsOverride', {
    width, height, deviceScaleFactor: 1, mobile: false,
  });
  if (transparent) {
    await cdp.send('Emulation.setDefaultBackgroundColorOverride', {
      color: { r: 0, g: 0, b: 0, a: 0 },
    });
  }
  await cdp.send('Page.navigate', { url });
  await waitFor(async () => (await cdp.eval('document.readyState')) === 'complete', {
    timeout: 10000, interval: 50, label: `load ${url}`,
  });
  return cdp;
}

async function main() {
  mkdirSync(ARTIFACTS, { recursive: true });
  const tmp = mkdtempSync(join(ROOT, 'm21-e2e-'));
  const fieldPng = join(ARTIFACTS, 'm21_shot_field.png');
  const noticePng = join(ARTIFACTS, 'm21_shot_notice.png');

  const tikbox = await startFakeTikBox();
  const gamePort = await freePort();
  const chromeDir = mkdtempSync(join(tmp, 'chrome-'));
  const bridgeLog = { text: '' };
  const gameLog = { text: '' };
  let game = null;
  let bridge = null;
  let chrome = null;
  let observer = null;
  let grace = null;

  const kill = async (child, label, timeout = 4000) => {
    if (!child || child.exitCode !== null || child.killed) return;
    child.kill('SIGTERM');
    await Promise.race([
      new Promise((resolve) => child.once('exit', resolve)),
      sleep(timeout),
    ]);
    if (child.exitCode === null) child.kill('SIGKILL');
  };

  try {
    game = spawn('python3', [
      '-m', 'tanktok', '--host', '127.0.0.1', '--port', String(gamePort), '--mode', 'two',
    ], {
      cwd: GAME_DIR,
      env: {
        ...process.env,
        PYTHONPATH: GAME_DIR,
        PYTHONUNBUFFERED: '1',
        TANKTOK_OPERATOR_TOKEN_FILE: '/dev/null',
        TANKTOK_BRIDGE_TOKEN: BRIDGE_TOKEN,
        TANKTOK_BRIDGE_TOKEN_FILE: '/dev/null',
      },
      stdio: ['ignore', 'pipe', 'pipe'],
    });
    game.stdout.on('data', (b) => { gameLog.text += b.toString(); });
    game.stderr.on('data', (b) => { gameLog.text += b.toString(); });

    // Bounded overall guard, beside the per-wait timeouts.
    grace = setTimeout(() => {
      console.error('FAIL: M21 exceeded its 110s budget');
      process.exitCode = 3;
      game?.kill('SIGKILL');
      bridge?.kill('SIGKILL');
      chrome?.kill('SIGKILL');
    }, 110000);

    await waitPort(gamePort);

    bridge = spawn('node', [join(REPO, 'bridge/index.mjs')], {
      cwd: join(REPO, 'bridge'),
      env: {
        ...process.env,
        TIKBOX_WS_URL: `ws://127.0.0.1:${tikbox.port}/ws`,
        TIKTOK_STREAM_ID: STREAM,
        GAME_WS_URL: `ws://127.0.0.1:${gamePort}/game`,
        TANKTOK_BRIDGE_TOKEN: BRIDGE_TOKEN,
        TANKTOK_DB: join(tmp, 'bridge.db'),
      },
      stdio: ['ignore', 'pipe', 'pipe'],
    });
    bridge.stdout.on('data', (b) => { bridgeLog.text += b.toString(); });
    bridge.stderr.on('data', (b) => { bridgeLog.text += b.toString(); });

    await waitLog(bridgeLog, 'tikbox_connected');
    await waitLog(bridgeLog, 'game_connected');
    check('real bridge connected to fake TikBox and the real game', true);

    // A viewer socket of our own reads the same state frames the panes read.
    const states = [];
    observer = new WebSocket(`ws://127.0.0.1:${gamePort}/game`);
    observer.binaryType = 'arraybuffer';
    observer.addEventListener('message', (ev) => {
      const b = Buffer.from(ev.data);
      if (b[0] === 0x03) {
        try {
          states.push({ ...JSON.parse(b.subarray(1).toString('utf8')), _at: Date.now() });
        } catch { /* a partial event frame is not state */ }
      }
    });
    await new Promise((resolve, reject) => {
      observer.addEventListener('open', resolve, { once: true });
      observer.addEventListener('error', () => reject(new Error('game observer socket error')), { once: true });
    });
    await waitFor(() => states.length > 0, { timeout: 10000, label: 'first state frame' });
    const aiming = await waitFor(
      () => states.find((s) => s.phase === 'AIMING'),
      { timeout: 15000, label: 'game reaches AIMING' },
    );
    check('game reached AIMING before the gift', aiming.phase === 'AIMING');

    // Browsers attach before the action so they receive the live frames.
    chrome = spawn('google-chrome', [
      '--headless=new',
      '--no-sandbox',
      '--disable-gpu',
      '--disable-dev-shm-usage',
      '--hide-scrollbars',
      '--no-first-run',
      '--no-default-browser-check',
      '--remote-allow-origins=*',
      '--remote-debugging-port=0',
      `--user-data-dir=${chromeDir}`,
      `--window-size=634,285`,
      'about:blank',
    ], { stdio: ['ignore', 'pipe', 'pipe'] });
    chrome.stdout.on('data', () => {});
    chrome.stderr.on('data', () => {});
    const debugPort = await readDevtoolsPort(chromeDir);
    await waitFor(async () => {
      try { return (await fetch(`http://127.0.0.1:${debugPort}/json/version`)).ok; } catch { return false; }
    }, { timeout: 10000, label: 'Chrome CDP endpoint' });

    const field = await newPage(
      debugPort, `http://127.0.0.1:${gamePort}/game?portrait=1`, 634, 285,
    );
    const notice = await newPage(
      debugPort, `http://127.0.0.1:${gamePort}/m/notice.html`, 634, 44,
    );
    // The pane is transparent on air.  A black backplate here makes "painted"
    // measurable: empty frames are black, a line of text is not.
    await notice.eval(`(() => {
      const s = document.createElement('style');
      s.textContent = 'html,body{background:#000!important;width:634px!important;height:44px!important;overflow:hidden}';
      document.head.appendChild(s);
      return true;
    })()`);
    // The OBS box is 634x285: the source canvas is 720x324, composited at band
    // width.  Scale it in the page so the capture is that real box, not a crop.
    await field.eval(`(() => {
      const s = document.createElement('style');
      s.textContent = 'html,body{width:634px!important;height:285px!important;overflow:hidden}'
        + '#panel{width:634px!important;height:285px!important;margin-top:0!important}';
      document.head.appendChild(s);
      return true;
    })()`);
    await waitFor(async () => (await field.eval(`(() => {
      const c = document.getElementById('panel');
      return !!c && c.width === 720 && c.height === 324;
    })()`)) === true, { timeout: 10000, label: 'portrait canvas 720x324' });
    await sleep(400);
    check('headless Chrome loaded field (634x285) and notice (634x44)', true);

    // 1. Gift envelope -> seated + turn.
    const viewerId = 'm21-viewer';
    tikbox.send(envelope('gift', viewerId, {
      gift_id: 5655,
      gift_name: 'Rose',
      diamond_count: 1,
      repeat_count: 1,
      gift_type: 1,
    }, { id: 'm21-gift-1', display_name: 'M21 Viewer' }));

    const seated = await waitFor(
      () => states.find((s) => (s.viewers || []).some((v) => v.id === viewerId)),
      { timeout: 15000, label: 'viewer seated in a state frame' },
    );
    const seat = seated.viewers.find((v) => v.id === viewerId);
    check('gift seated the new viewer in a state frame', seat.team === 0 || seat.team === 1,
      `team=${seat.team}`);
    const granted = await waitFor(
      () => states.find((s) => (s.viewers || []).some((v) => v.id === viewerId && v.up)),
      { timeout: 15000, label: 'viewer granted the turn' },
    );
    check('viewer was granted a turn (viewers[].up)', Boolean(granted));

    // 2. Chat grammar -> aim/power -> fire.
    tikbox.send(envelope('chat', viewerId, { comment: 'a:45 p:70' }, { id: 'm21-chat-aim' }));
    await sleep(600);
    const baseline = states[states.length - 1];

    // The notice line is a one-frame event, so keep Chrome's own frame stream:
    // a CDP screenshot command started after detection can miss it.
    const noticeFrames = [];
    notice.on('Page.screencastFrame', (f) => {
      noticeFrames.push({ t: Date.now(), data: f.data });
      if (noticeFrames.length > 300) noticeFrames.shift();
      notice.send('Page.screencastFrameAck', { sessionId: f.sessionId }).catch(() => {});
    });
    await notice.send('Page.startScreencast', {
      format: 'png', everyNthFrame: 1, maxWidth: 634, maxHeight: 44,
    });

    const fireAt = Date.now();
    tikbox.send(envelope('chat', viewerId, { comment: 'fire' }, { id: 'm21-chat-fire' }));

    // Resolution, not departure: the shot resolves when the turn advances or a
    // hit lands.  FLIGHT alone is only the shell leaving the barrel.
    const resolved = await waitFor(() => states.find((s) => s._at >= fireAt && (
      s.turn !== baseline.turn ||
      (s.event && s.event.kind === 'hit')
    )), { timeout: 25000, label: 'shot resolved (turn advanced or hit event)' });
    const resolvedAt = Date.now();
    const changed = resolved.turn !== baseline.turn || Boolean(resolved.event);
    check('fire resolved and changed the game state', changed,
      `before=${baseline.phase}/${baseline.turn} after=${resolved.phase}/${resolved.turn}`);

    // 3. Pixels at the resolving moment.  The field is stable; the notice is a
    // transient, so pick the frame Chrome actually composited around resolution.
    const fieldShot = await field.capture(fieldPng);
    await sleep(900);
    await notice.send('Page.stopScreencast').catch(() => {});

    let noticeShot = null;
    for (const frame of noticeFrames) {
      if (frame.t < fireAt - 300 || frame.t > resolvedAt + 1500) continue;
      let decoded;
      try { decoded = decodePngBuffer(Buffer.from(frame.data, 'base64')); } catch { continue; }
      if (decoded.width !== 634 || decoded.height !== 44) continue;
      if (decoded.nonBlack <= 0) continue;
      const distance = Math.abs(frame.t - resolvedAt);
      if (!noticeShot || distance < noticeShot.distance) {
        noticeShot = { ...decoded, t: frame.t, distance, data: frame.data };
      }
    }
    assert.ok(noticeShot, 'notice screencast captured a frame around resolution');
    writeFileSync(noticePng, Buffer.from(noticeShot.data, 'base64'));
    check('notice pane painted at the resolving moment', noticeShot.nonBlack > 0,
      `nonBlack=${noticeShot.nonBlack} dt=${noticeShot.t - resolvedAt}ms`);
    check('notice capture is within 1.2s of resolution', noticeShot.distance <= 1200,
      `dt=${noticeShot.t - resolvedAt}ms`);
    writeFileSync(join(ARTIFACTS, 'm21_shot_state.json'), JSON.stringify({
      viewer: viewerId,
      seated: seat,
      before: { phase: baseline.phase, turn: baseline.turn, round: baseline.round },
      resolved: {
        phase: resolved.phase, turn: resolved.turn, round: resolved.round,
        event: resolved.event ?? null,
      },
      png: {
        field: { ...fieldShot, bytes: statSync(fieldPng).size },
        notice: { ...noticeShot, bytes: statSync(noticePng).size },
      },
    }, null, 2));

    // 4. Assertions on the captured pixels.
    check('field PNG exists at 634x285', statSync(fieldPng).size > 0 &&
      fieldShot.width === 634 && fieldShot.height === 285,
      `${fieldShot.width}x${fieldShot.height}`);
    check('field painted art (non-black pixels)', fieldShot.nonBlack > 1000,
      `nonBlack=${fieldShot.nonBlack}`);
    check('field is a rendered scene, not a flat fill', fieldShot.colors > 8,
      `colors=${fieldShot.colors}`);
    check('notice PNG exists at 634x44', statSync(noticePng).size > 0 &&
      noticeShot.width === 634 && noticeShot.height === 44,
      `${noticeShot.width}x${noticeShot.height}`);

    console.log('');
    console.log(`field PNG:  ${fieldPng} (${statSync(fieldPng).size} bytes, ${fieldShot.nonBlack} non-black px)`);
    console.log(`notice PNG: ${noticePng} (${statSync(noticePng).size} bytes, ${noticeShot.nonBlack} painted px, ${noticeShot.t - resolvedAt}ms from resolution)`);
    console.log(`resolved:   ${baseline.phase}/${baseline.turn} -> ${resolved.phase}/${resolved.turn}` +
      (resolved.event ? ` event=${resolved.event.kind}:${resolved.event.text}` : ''));
    console.log(`checks:     ${CHECKS.length} passed`);
    return 0;
  } catch (err) {
    console.error(`\nFAIL: ${err.message}`);
    if (bridgeLog.text) console.error(`\n--- bridge log ---\n${bridgeLog.text.slice(-4000)}`);
    if (gameLog.text) console.error(`\n--- game log ---\n${gameLog.text.slice(-4000)}`);
    return 1;
  } finally {
    if (grace) clearTimeout(grace);
    try { observer?.close(); } catch { /* already closed */ }
    await kill(bridge, 'bridge');
    await kill(game, 'game');
    await kill(chrome, 'chrome');
    await tikbox.close();
    rmSync(tmp, { recursive: true, force: true });
  }
}

process.exitCode = await main();
